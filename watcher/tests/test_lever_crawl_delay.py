"""api.lever.co/robots.txt asks every client for ``Crawl-delay: 1``."""

from __future__ import annotations

import threading

from watcher.config import CompanyCfg
from watcher.sources import lever


class Clock:
    def __init__(self) -> None:
        self.now, self.slept, self.starts = 100.0, [], []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _install(monkeypatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(lever, "time", clock, raising=False)
    monkeypatch.setattr(lever, "_last_start", None, raising=False)

    def fetch(url, source_name):
        clock.starts.append(clock.now)
        return []

    monkeypatch.setattr(lever, "fetch_json", fetch)
    return clock


def _board(name: str) -> CompanyCfg:
    return CompanyCfg(name=name, ats="lever", token=name)


def test_two_boards_are_never_requested_within_a_second(monkeypatch) -> None:
    clock = _install(monkeypatch)
    lever.LeverSource().fetch(_board("alpha"))
    clock.now += 0.25
    lever.LeverSource().fetch(_board("beta"))
    clock.now += 5
    lever.LeverSource().fetch(_board("gamma"))

    assert clock.slept == [0.75]
    assert clock.starts == [100.0, 101.0, 106.0]


def test_workers_share_the_one_delay(monkeypatch) -> None:
    clock = _install(monkeypatch)
    workers = [
        threading.Thread(target=lever.LeverSource().fetch, args=(_board(name),))
        for name in ("alpha", "beta", "gamma", "delta")
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()

    starts = sorted(clock.starts)
    assert [b - a for a, b in zip(starts, starts[1:])] == [1.0, 1.0, 1.0]
