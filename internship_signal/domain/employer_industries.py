"""Which industry each employer is in.

An employer's industry says what the company does. It is separate from a
posting's role: an accounting internship at a software company is accounting
work in software. ``employer_industries.json`` covers the watched employers.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

_PATH = Path(__file__).with_name("employer_industries.json")


@lru_cache(maxsize=1)
def _data() -> tuple[dict[str, str], dict[str, str]]:
    raw = json.loads(_PATH.read_text(encoding="utf-8"))
    labels = {item["id"]: item["label"] for item in raw["industries"]}
    return labels, raw["employers"]


def industry_labels() -> dict[str, str]:
    return _data()[0]


def industry_of(employer: str) -> str:
    """The industry id of a watched employer, or ``""`` when it is not listed."""

    return _data()[1].get(employer, "")
