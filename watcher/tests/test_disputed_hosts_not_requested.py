"""A whole collection never reaches a host whose rules are disputed or disallow it."""

from __future__ import annotations

import socket
from dataclasses import replace

from watcher.config import DEFAULT_WATCHLIST_PATH, load_watchlist
from watcher.run import collect_rows

# robots.txt disallows the requested path (first four) or the employer's website
# terms bar automated collection, applicability to its hosted board unconfirmed.
DISPUTED_HOSTS = frozenset(
    {
        "api.smartrecruiters.com",
        "jobs.sap.com",
        "www.shopify.com",
        "recruiting2.ultipro.com",
        "egug.fa.us2.oraclecloud.com",
        "bloomberg.avature.net",
    }
)


def test_a_whole_collection_never_reaches_a_disputed_host(monkeypatch):
    attempts: list[str] = []

    def lookup(host, *_args, **_kwargs):
        attempts.append(str(host))
        raise OSError("network disabled in this test")

    def connect(_socket, address):
        attempts.append(str(address[0]))
        raise OSError("network disabled in this test")

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr("watcher.sources.retry.retry_delay", lambda *_args, **_kwargs: 0.0)

    # Workday tenants only request their own *.myworkdayjobs.com hosts, and
    # their pacing would make this test take minutes.
    config = load_watchlist(DEFAULT_WATCHLIST_PATH)
    collect_rows(replace(config, companies=tuple(c for c in config.companies if c.ats != "workday")))

    assert len(set(attempts)) > 20
    assert DISPUTED_HOSTS.isdisjoint(attempts)
