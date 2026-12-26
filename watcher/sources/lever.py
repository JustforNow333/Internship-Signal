"""Lever source adapter."""

from __future__ import annotations

import threading
import time
from typing import Any

from watcher.config import CompanyCfg
from watcher.sources.contracts import SourceSchemaError, require_token
from watcher.sources.direct import SinglePayloadDirectAdapter
from watcher.sources.parsing import ensure_list
from watcher.sources.rows import iso_date, make_row
from watcher.sources.sanitize import html_to_text
from watcher.sources.transport import fetch_json


# api.lever.co/robots.txt asks for a second between requests, whichever board.
CRAWL_DELAY_SECONDS = 1.0
_turn = threading.Lock()
_last_start: float | None = None


def _wait_for_turn() -> None:
    global _last_start
    with _turn:
        if _last_start is not None:
            remaining = _last_start + CRAWL_DELAY_SECONDS - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
        _last_start = time.monotonic()


class LeverSource(SinglePayloadDirectAdapter):
    name = "lever"

    @staticmethod
    def endpoint(token: str) -> str:
        return f"https://api.lever.co/v0/postings/{token}?mode=json"

    def fetch(self, company: CompanyCfg) -> list[dict]:
        token = require_token(company, self.name)
        _wait_for_turn()
        return self.parse(fetch_json(self.endpoint(token), self.name), company)

    def _records_from_payload(self, payload: Any, company: CompanyCfg) -> list:
        return ensure_list(payload, self.name, "payload")

    def _parse_record(self, posting: Any, company: CompanyCfg) -> dict:
        if not isinstance(posting, dict):
            raise SourceSchemaError("lever expected each posting to be an object")

        title = str(posting.get("text") or "").strip()
        source_url = str(posting.get("applyUrl") or posting.get("hostedUrl") or "").strip()
        if not title or not source_url:
            raise SourceSchemaError("lever posting missing required text or URL")

        categories = posting.get("categories") or {}
        if categories is not None and not isinstance(categories, dict):
            raise SourceSchemaError("lever posting categories must be an object")

        location = _location(categories)
        requirements = _requirements(posting.get("lists"))

        return make_row(
            source="direct",
            source_adapter=self.name,
            company=company.name,
            title=title,
            location=location,
            compensation=_salary_range(posting.get("salaryRange")),
            description=_description(posting),
            requirements=requirements,
            source_url=source_url,
            date_posted=iso_date(posting.get("createdAt")),
            remote_status=_remote_status(posting.get("workplaceType")),
            extra={
                "source_id": str(posting.get("id") or ""),
                "source_requisition_id": str(posting.get("id") or ""),
                "source_system": self.name,
                "posting_url": str(posting.get("hostedUrl") or ""),
                "country": str(posting.get("country") or "").strip(),
            },
        )


def _location(categories: dict) -> str:
    all_locations = categories.get("allLocations")
    if isinstance(all_locations, list) and all_locations:
        return ", ".join(str(location).strip() for location in all_locations if str(location).strip())
    return str(categories.get("location") or "").strip()


def _description(posting: dict) -> str:
    parts = [
        posting.get("descriptionPlain"),
        posting.get("descriptionBodyPlain"),
        posting.get("additionalPlain"),
    ]
    return "\n\n".join(str(part).strip() for part in parts if str(part or "").strip())


def _requirements(lists: Any) -> str:
    if not isinstance(lists, list):
        return ""

    selected = []
    for section in lists:
        if not isinstance(section, dict):
            continue
        heading = str(section.get("text") or "").strip()
        content = html_to_text(section.get("content"))
        if not content:
            continue
        if any(term in heading.lower() for term in ("requirement", "qualification", "experience")):
            selected.append(f"{heading}: {content}" if heading else content)
    return "\n\n".join(selected)


def _remote_status(workplace_type: Any) -> str:
    value = str(workplace_type or "").strip().lower()
    return {
        "remote": "Remote",
        "hybrid": "Hybrid",
        "onsite": "On-site",
        "on-site": "On-site",
    }.get(value, "")


def _salary_range(value: Any) -> str:
    if not isinstance(value, dict):
        return ""

    minimum = value.get("min")
    maximum = value.get("max")
    currency = str(value.get("currency") or "").upper()
    interval = str(value.get("interval") or "").lower()
    if minimum is None and maximum is None:
        return ""

    prefix = "$" if currency == "USD" else f"{currency} " if currency else ""
    suffix = {
        "per-year-salary": " per year",
        "per-month-salary": " per month",
        "per-week-salary": " per week",
        "per-day-wage": " per day",
        "per-hour-wage": " per hour",
    }.get(interval, "")

    def money(amount: Any) -> str:
        try:
            return f"{prefix}{float(amount):,.0f}"
        except (TypeError, ValueError):
            return f"{prefix}{amount}"

    if minimum is not None and maximum is not None:
        return f"{money(minimum)} - {money(maximum)}{suffix}"
    return f"{money(minimum if minimum is not None else maximum)}{suffix}"
