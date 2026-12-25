"""American Express's website terms bar automated collection.

Whether they cover its Oracle-hosted board is unconfirmed, so this is a precaution: it is never requested.
"""

from __future__ import annotations

import socket
from dataclasses import replace

import pytest

from watcher.config import DEFAULT_WATCHLIST_PATH, load_watchlist
from watcher.run import collect_rows

NAMES = ('American Express',)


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


@pytest.mark.parametrize("name", NAMES)
def test_the_employer_causes_no_network_activity(network_attempts, name):
    config = load_watchlist(DEFAULT_WATCHLIST_PATH)
    (company,) = [item for item in config.companies if item.name == name]
    only = replace(
        config, companies=(company,), github_listing_sources=(), github_listing_urls=()
    )

    rows, errors = collect_rows(only)

    assert network_attempts == []
    assert (rows, errors) == ([], [])
    assert config.effective_github_listing_sources()


def test_no_configured_employer_uses_the_disallowed_host():
    config = load_watchlist(DEFAULT_WATCHLIST_PATH)

    assert not [
        company.name
        for company in config.companies
        if company.oracle_hcm_host == "egug.fa.us2.oraclecloud.com"
    ]
