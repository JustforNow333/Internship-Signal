"""Password and opaque-token primitives for hosted authentication."""

from __future__ import annotations

import hashlib
import secrets
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from email_validator import EmailNotValidError, validate_email

MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 1024

_PASSWORD_HASHER = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
)
# Precomputed with the parameters above so that importing this module performs
# no Argon2 operation. It verifies the fixed string below and nothing real.
_DUMMY_PASSWORD_HASH = (
    "$argon2id$v=19$m=65536,t=3,p=4$T5K5qTsrbg5X8Y48lbcE2g$"
    "EnV1MRTEeGt06c/IoOUqqCNgLBII/UwRHgxpaVEWGeo"
)

HASHING_CONCURRENCY = 2
HASHING_MAX_WAITERS = 8
HASHING_WAIT_SECONDS = 2.0


class HashingBusy(Exception):
    """No hashing permit became available within the bounded wait."""


class HashingGate:
    """Bounded admission to memory-hard hashing.

    At most ``permits`` operations run at once, at most ``max_waiters`` callers
    wait, and each waits at most ``wait_seconds``. Waiter accounting is
    synchronized, so the bound holds exactly under concurrency.
    """

    def __init__(
        self,
        permits: int = HASHING_CONCURRENCY,
        max_waiters: int = HASHING_MAX_WAITERS,
        wait_seconds: float = HASHING_WAIT_SECONDS,
    ) -> None:
        self._semaphore = threading.BoundedSemaphore(permits)
        self._max_waiters = max_waiters
        self._wait_seconds = wait_seconds
        self._lock = threading.Lock()
        self._waiters = 0

    def acquire(self) -> None:
        if self._semaphore.acquire(blocking=False):
            return
        with self._lock:
            if self._waiters >= self._max_waiters:
                raise HashingBusy
            self._waiters += 1
        try:
            deadline = time.monotonic() + self._wait_seconds
            if not self._semaphore.acquire(
                timeout=max(0.0, deadline - time.monotonic())
            ):
                raise HashingBusy
        finally:
            with self._lock:
                self._waiters -= 1

    def release(self) -> None:
        self._semaphore.release()

    @contextmanager
    def permit(self) -> Iterator[None]:
        self.acquire()
        try:
            yield
        finally:
            self.release()


_HASHING_GATE = HashingGate()


def hashing_permit():
    """Context manager holding one of this process's hashing permits."""

    return _HASHING_GATE.permit()


def normalized_email(value: str) -> tuple[str, str]:
    try:
        result = validate_email(value.strip(), check_deliverability=False)
    except EmailNotValidError as exc:
        raise ValueError("Enter a valid email address.") from exc
    display_email = result.normalized
    return display_email, display_email.casefold()


def validate_password(value: str) -> str:
    if len(value) < MIN_PASSWORD_LENGTH:
        raise ValueError(
            f"Password must contain at least {MIN_PASSWORD_LENGTH} characters."
        )
    if len(value) > MAX_PASSWORD_LENGTH:
        raise ValueError(f"Password must not exceed {MAX_PASSWORD_LENGTH} characters.")
    return value


def hash_password(password: str) -> str:
    return _PASSWORD_HASHER.hash(validate_password(password))


def verify_password(password_hash: str, candidate: str) -> bool:
    try:
        return _PASSWORD_HASHER.verify(password_hash, candidate)
    except (InvalidHashError, VerificationError, VerifyMismatchError):
        return False


def verify_dummy_password(candidate: str) -> None:
    verify_password(_DUMMY_PASSWORD_HASH, candidate)


def new_token() -> str:
    return secrets.token_urlsafe(48)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
