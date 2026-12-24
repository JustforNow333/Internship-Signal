"""Arm's site terms require written permission, so its site is never requested."""

from __future__ import annotations

import socket
from dataclasses import replace

import pytest

from watcher.config import DEFAULT_WATCHLIST_PATH, load_watchlist
from watcher.run import collect_rows


@pytest.fixture
def network_attempts(monkeypatch):
    attempts: list[str] = []

    def lookup(host, *_args, **_kwargs):
        attempts.append(str(host))
        raise OSError("network disabled in this test")

    def connect(_socket, address):
        attempts.append(str(address))
        raise OSError("network disabled in this test")

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket.socket, "connect", connect)
    return attempts


def test_arm_causes_no_network_activity_and_feeds_stay_configured(network_attempts):
    config = load_watchlist(DEFAULT_WATCHLIST_PATH)
    (arm,) = [company for company in config.companies if company.name == "Arm"]
    only_arm = replace(
        config, companies=(arm,), github_listing_sources=(), github_listing_urls=()
    )

    rows, errors = collect_rows(only_arm)

    assert network_attempts == []
    assert (rows, errors) == ([], [])
    assert config.effective_github_listing_sources()


def test_no_configured_employer_reads_the_arm_careers_site():
    config = load_watchlist(DEFAULT_WATCHLIST_PATH)

    assert not [
        company.name
        for company in config.companies
        if company.talentbrew_host == "careers.arm.com"
    ]
