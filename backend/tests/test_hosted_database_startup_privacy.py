"""Startup privacy of hosted engine construction (C15, F4).

``HostedServices.build`` constructs the hosted engines at startup. SQLAlchemy
resolves the dialect and driver inside ``create_engine``: an unknown driver
suffix raises an error whose text quotes the supplied identifier, and an
uninstalled driver raises ``ImportError``. Neither may put configuration text
into a startup traceback. These tests are base-compatible: they only use
``HostedServices.build``, ``HostedSettings.from_env`` and the in-memory mailer,
and catch the startup error as a plain ``Exception``.
"""

from __future__ import annotations

import traceback

import pytest

CANARY = "isigcanarydrv7f3a91c2"
UNINSTALLED_DRIVER = "pg8000"
UNINSTALLED_DRIVER_URL = (
    f"postgresql+{UNINSTALLED_DRIVER}://user:pw@db.example.invalid/hosted"
)
FIXED_MESSAGE = "DATABASE_URL or HOSTED_DATABASE_URL must be a valid PostgreSQL URL"


def _build_with(monkeypatch, url: str):
    from app.hosted.mailer import InMemoryMailer
    from app.hosted.services import HostedServices
    from app.hosted.settings import HostedSettings

    monkeypatch.delenv("HOSTED_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", url)
    settings = HostedSettings.from_env()
    return HostedServices.build(settings=settings, mailer=InMemoryMailer())


def _formatted(error: BaseException) -> str:
    return "".join(traceback.format_exception(type(error), error, error.__traceback__))


@pytest.mark.parametrize(
    "url",
    [
        f"postgresql+{CANARY}://user:pw@db.example.invalid:5432/hosted",
        f"postgresql+{CANARY}://{CANARY}@db.example.invalid/hosted?x={CANARY}",
    ],
    ids=["unknown-driver", "unknown-driver-with-canary-elsewhere"],
)
def test_an_unsupported_driver_suffix_never_reaches_the_startup_traceback(
    monkeypatch, url
) -> None:
    error: Exception | None = None
    try:
        _build_with(monkeypatch, url)
    except Exception as caught:  # noqa: BLE001 - any startup error type
        error = caught

    assert error is not None, "startup must refuse an unsupported driver"
    rendered = _formatted(error)
    assert CANARY not in rendered
    assert CANARY not in str(error) and CANARY not in repr(error)
    assert str(error) == FIXED_MESSAGE
    assert error.__cause__ is None
    assert error.__context__ is None


def test_an_uninstalled_driver_is_the_fixed_configuration_error(monkeypatch) -> None:
    import importlib.util

    if importlib.util.find_spec(UNINSTALLED_DRIVER) is not None:  # pragma: no cover
        pytest.skip("the driver is installed; this case needs an absent driver")
    error: Exception | None = None
    try:
        _build_with(monkeypatch, UNINSTALLED_DRIVER_URL)
    except Exception as caught:  # noqa: BLE001 - any startup error type
        error = caught

    assert error is not None
    rendered = _formatted(error)
    # The test's own source lines never contain the driver name, so any
    # occurrence would come from the startup error or its chain.
    assert UNINSTALLED_DRIVER not in rendered
    assert str(error) == FIXED_MESSAGE
    assert error.__cause__ is None
    assert error.__context__ is None


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://user:pw@db.example.invalid/hosted",
        "postgres://user:pw@db.example.invalid/hosted",
        "postgresql+psycopg://user:pw@db.example.invalid/hosted",
    ],
)
def test_a_supported_driver_still_builds_without_connecting(monkeypatch, url) -> None:
    services = _build_with(monkeypatch, url)
    try:
        assert services.database is not None
        assert services.database.engine.dialect.name == "postgresql"
        assert services.database.engine.dialect.driver == "psycopg"
    finally:
        services.database.dispose()
