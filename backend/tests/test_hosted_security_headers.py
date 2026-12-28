"""Browser security headers on API responses, and no API docs in production."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app

REPO_ROOT = Path(__file__).resolve().parents[2]
EXPECTED = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "content-security-policy": "default-src 'none'; base-uri 'none'; frame-ancestors 'none'",
    "cache-control": "no-store",
}


def _headers_of(response) -> dict[str, str]:
    return {name: response.headers.get(name) for name in EXPECTED}


@pytest.mark.parametrize(
    "method, path, options",
    [
        ("get", "/api/health", {}),
        ("get", "/api/me", {}),
        ("get", "/api/nothing-here", {}),
        ("put", "/api/preferences", {"content": b"x" * (65 * 1024)}),
        ("post", "/api/auth/login", {"json": {"email": "not-an-address", "password": "x"}}),
        ("post", "/api/auth/logout/", {}),
    ],
    ids=["ok", "unauthorized", "missing", "too-large", "invalid", "slash-redirect"],
)
def test_every_api_response_carries_the_security_headers(method, path, options) -> None:
    response = getattr(TestClient(app), method)(path, follow_redirects=False, **options)

    assert _headers_of(response) == EXPECTED


def test_strict_transport_follows_the_secure_cookie_setting(monkeypatch) -> None:
    settings = app.state.hosted_services.settings
    client = TestClient(app, base_url="https://testserver")
    for secure, expected in ((False, None), (True, "max-age=31536000")):
        monkeypatch.setattr(
            app.state.hosted_services,
            "settings",
            type(settings)(**{**settings.__dict__, "secure_cookies": secure}),
        )
        assert client.get("/api/health").headers.get("strict-transport-security") == expected


PROBE = r"""
import json
from fastapi.testclient import TestClient
from app.main import app

client = TestClient(app)
print("PROBE" + json.dumps({p: client.get(p).status_code for p in ("/docs", "/redoc", "/openapi.json", "/api/health")}))
"""


@pytest.mark.parametrize(
    "production, expected",
    [(True, 404), (False, 200)],
    ids=["on-railway", "local"],
)
def test_api_docs_are_not_served_in_production(production, expected) -> None:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("RAILWAY_") and key not in {"HOSTED_DATABASE_URL", "DATABASE_URL"}
    }
    env["PYTHONPATH"] = os.pathsep.join([str(REPO_ROOT), str(REPO_ROOT / "backend")])
    if production:
        env["RAILWAY_ENVIRONMENT_ID"] = "test-environment"

    probe = subprocess.run(
        [sys.executable, "-c", PROBE], env=env, cwd=REPO_ROOT, capture_output=True, text=True
    )

    assert probe.returncode == 0, probe.stderr
    found = json.loads(probe.stdout.split("PROBE", 1)[1])
    assert found == {"/docs": expected, "/redoc": expected, "/openapi.json": expected, "/api/health": 200}
