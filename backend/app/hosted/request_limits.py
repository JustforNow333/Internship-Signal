"""Process-local limits on anonymous requests that make the service send mail.

Two layers, both held only in memory, so a restart forgets them:

* per visitor, for requests that arrive with ``CF-Connecting-IP``. The address
  is kept only as a digest under a key drawn at start-up. Requests without the
  header are not grouped, so people behind one proxy are never limited
  together. A caller who reaches the origin without Cloudflare can forge the
  header, which is what the second layer is for;
* a service-wide ceiling on account mail (verification and password reset),
  which no request header can move. It keeps a signup loop from using up the
  mail provider's daily quota or mailing strangers without bound.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import math
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable

HOUR = 3600
DAY = 86400
# Generous: a room of students behind one campus address signing up together.
PER_ADDRESS_RULES = ((20, HOUR), (50, DAY))
DEFAULT_MAIL_PER_HOUR = 30
DEFAULT_MAIL_PER_DAY = 60
MAX_TRACKED_ADDRESSES = 10_000


class SlidingWindow:
    """Counts events per key; ``rules`` are ``(limit, window seconds)`` pairs."""

    def __init__(
        self,
        rules: tuple[tuple[int, int], ...],
        clock: Callable[[], float],
        max_keys: int = MAX_TRACKED_ADDRESSES,
    ) -> None:
        self._rules = rules
        self._clock = clock
        self._max_keys = max_keys
        self._longest = max(window for _limit, window in rules)
        self._events: dict[bytes, deque[float]] = {}
        self._lock = threading.Lock()

    def retry_after(self, key: bytes) -> int:
        """Whole seconds until another event is allowed; 0 when it is now."""

        with self._lock:
            return self._wait(key, self._clock())

    def record(self, key: bytes) -> None:
        with self._lock:
            self._add(key, self._clock())

    def admit(self, key: bytes) -> int:
        """``retry_after``, recording the event when it is allowed."""

        with self._lock:
            now = self._clock()
            wait = self._wait(key, now)
            if not wait:
                self._add(key, now)
            return wait

    def keys(self) -> list[bytes]:
        with self._lock:
            return list(self._events)

    def _wait(self, key: bytes, now: float) -> int:
        events = self._events.get(key)
        if events is None:
            return 0
        while events and events[0] <= now - self._longest:
            events.popleft()
        wait = 0.0
        for limit, window in self._rules:
            if len(events) >= limit:
                wait = max(wait, events[-limit] + window - now)
        return math.ceil(wait) if wait > 0 else 0

    def _add(self, key: bytes, now: float) -> None:
        events = self._events.get(key)
        if events is None:
            while len(self._events) >= self._max_keys:
                self._events.pop(next(iter(self._events)))
            events = self._events[key] = deque(
                maxlen=max(limit for limit, _window in self._rules)
            )
        events.append(now)


class RequestLimits:
    _ALL_MAIL = b"account-mail"

    def __init__(
        self,
        *,
        mail_per_hour: int = DEFAULT_MAIL_PER_HOUR,
        mail_per_day: int = DEFAULT_MAIL_PER_DAY,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._key = secrets.token_bytes(32)
        self._addresses = SlidingWindow(PER_ADDRESS_RULES, clock)
        self._mail = SlidingWindow(
            ((mail_per_hour, HOUR), (mail_per_day, DAY)), clock
        )

    def admit_address(self, header: str | None) -> int:
        digest = self._address_digest(header)
        return 0 if digest is None else self._addresses.admit(digest)

    def mail_retry_after(self) -> int:
        return self._mail.retry_after(self._ALL_MAIL)

    def record_mail(self) -> None:
        self._mail.record(self._ALL_MAIL)

    def tracked_addresses(self) -> list[bytes]:
        return self._addresses.keys()

    def _address_digest(self, header: str | None) -> bytes | None:
        try:
            address = ipaddress.ip_address((header or "").strip())
        except ValueError:
            return None
        if address.version == 6 and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        # One subscriber holds a whole IPv6 /64.
        visitor = str(
            ipaddress.IPv6Network((int(address), 64), strict=False)
            if address.version == 6
            else address
        )
        return hmac.new(self._key, visitor.encode(), hashlib.sha256).digest()
