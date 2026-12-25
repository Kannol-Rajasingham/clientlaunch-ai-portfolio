from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api import authentication
from app.core.config import Settings
from app.db import session as runtime_db
from app.main import create_app

FRONTEND_ORIGIN = "https://clientlaunch-web.example.test"
AUTH_ME = "/api/v1/auth/me"


def test_auth_me_allows_bearer_preflight_without_auth_or_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verify_token = AsyncMock(side_effect=AssertionError("Preflight must skip authentication"))
    create_engine = Mock(side_effect=AssertionError("Preflight must skip database initialization"))
    monkeypatch.setattr(authentication, "verify_access_token", verify_token)
    monkeypatch.setattr(runtime_db, "create_runtime_engine", create_engine)
    settings = Settings(cors_allowed_origins=(FRONTEND_ORIGIN,), _env_file=None)

    with TestClient(create_app(settings)) as client:
        response = client.options(
            AUTH_ME,
            headers={
                "Origin": FRONTEND_ORIGIN,
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization",
            },
        )

    verify_token.assert_not_called()
    create_engine.assert_not_called()
    assert response.status_code == 200, response.text
    assert response.headers["access-control-allow-origin"] == FRONTEND_ORIGIN
    assert response.headers["access-control-allow-methods"] == "GET"
    allowed_headers = {
        header.strip().lower()
        for header in response.headers["access-control-allow-headers"].split(",")
    }
    assert "authorization" in allowed_headers
    assert "*" not in allowed_headers
    assert "access-control-allow-credentials" not in response.headers


@pytest.mark.parametrize(
    "origin, method, request_headers, rejected_part",
    [
        ("https://other.example.test", "GET", "authorization", "origin"),
        (FRONTEND_ORIGIN, "POST", "authorization", "method"),
        (FRONTEND_ORIGIN, "GET", "authorization, x-custom", "headers"),
    ],
    ids=["unlisted-origin", "unsupported-method", "unapproved-header"],
)
def test_auth_me_rejects_unapproved_preflight(
    origin: str, method: str, request_headers: str, rejected_part: str
) -> None:
    settings = Settings(cors_allowed_origins=(FRONTEND_ORIGIN,), _env_file=None)

    with TestClient(create_app(settings)) as client:
        response = client.options(
            AUTH_ME,
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": method,
                "Access-Control-Request-Headers": request_headers,
            },
        )

    assert response.status_code == 400
    assert response.text == f"Disallowed CORS {rejected_part}"
    if rejected_part == "origin":
        assert "access-control-allow-origin" not in response.headers


@pytest.mark.parametrize("origin", ["http://127.0.0.1:5173", "http://localhost:5173"])
def test_health_allows_local_frontend_origins(
    monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    monkeypatch.delenv("CLIENTLAUNCH_CORS_ALLOWED_ORIGINS", raising=False)

    with TestClient(create_app(Settings(_env_file=None))) as client:
        response = client.get("/api/v1/health", headers={"Origin": origin})

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == origin


def test_configured_cors_origin_replaces_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    origin = "http://localhost:4173"
    monkeypatch.setenv("CLIENTLAUNCH_CORS_ALLOWED_ORIGINS", f'["{origin}"]')

    with TestClient(create_app(Settings(_env_file=None))) as client:
        allowed = client.options(
            "/api/v1/health",
            headers={"Origin": origin, "Access-Control-Request-Method": "GET"},
        )
        denied = client.get(
            "/api/v1/health", headers={"Origin": "http://localhost:5173"}
        )

    assert allowed.status_code == 200
    assert allowed.headers["access-control-allow-origin"] == origin
    assert denied.status_code == 200
    assert "access-control-allow-origin" not in denied.headers


def test_cors_rejects_wildcard_origin() -> None:
    with pytest.raises(ValidationError, match="CORS origins must be explicitly listed"):
        Settings(cors_allowed_origins=("*",), _env_file=None)


def test_deployed_https_origin_allows_only_configured_get(monkeypatch: pytest.MonkeyPatch) -> None:
    origin = "https://clientlaunch-web.example.test"
    monkeypatch.setenv("CLIENTLAUNCH_CORS_ALLOWED_ORIGINS", f'["{origin}"]')
    with TestClient(create_app(Settings(_env_file=None))) as client:
        health = client.get("/api/v1/health")
        allowed = client.get("/api/v1/health", headers={"Origin": origin})
        denied = client.get(
            "/api/v1/health", headers={"Origin": "https://other.example.test"}
        )
        denied_method = client.options(
            "/api/v1/health",
            headers={"Origin": origin, "Access-Control-Request-Method": "POST"},
        )
        denied_header = client.options(
            "/api/v1/health",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "x-custom",
            },
        )

    assert health.status_code == allowed.status_code == denied.status_code == 200
    assert allowed.headers["access-control-allow-origin"] == origin
    assert "access-control-allow-origin" not in denied.headers
    assert denied_method.status_code == denied_header.status_code == 400


@pytest.mark.parametrize(
    "origin",
    [
        "null",
        "https://*.example.test",
        "http://clientlaunch-web.example.test",
        "https://clientlaunch-web.example.test/",
        "https://clientlaunch-web.example.test/path",
        "https://clientlaunch-web.example.test?query=1",
        "https://clientlaunch-web.example.test#fragment",
        "https://user@clientlaunch-web.example.test",
        "https://clientlaunch-web.example.test:65536",
        "https://clientlaunch-web.example.test:443",
        "https://invalid..example.test",
        "https://-invalid.example.test",
        "https://127.1",
        "https://clientlaunch-web.example.test\n",
    ],
)
def test_cors_rejects_unsafe_or_noncanonical_origins(origin: str) -> None:
    with pytest.raises(ValidationError, match="CORS origins"):
        Settings(cors_allowed_origins=(origin,), _env_file=None)
