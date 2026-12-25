import json
import sys
from unittest.mock import Mock

import httpx
import pytest

from app.core.config import Settings
from app.integrations import supabase_auth
from backend.scripts import supabase_auth_diagnostic as diagnostic
from backend.tests.test_authentication import NOW, ORIGIN, PUBLISHABLE, SECRET, USER_ID, token_for, verified_user

PROJECT_REF = "abcdefghijklmnopqrst"
PASSWORD_WORD = "synthetic-diagnostic-password"
REFRESH = "synthetic-diagnostic-refresh"
MARKER = f"clientlaunch-auth-diag-{USER_ID.hex}"
EMAIL = f"{MARKER}@example.com"


@pytest.fixture
def settings():
    return Settings(_env_file=None, supabase_url=ORIGIN, supabase_publishable_key=PUBLISHABLE, supabase_secret_key=SECRET)


def test_diagnostic_requires_explicit_confirmation_before_loading_settings(monkeypatch):
    loader = Mock(side_effect=AssertionError("Settings loaded without confirmation"))
    monkeypatch.setattr(diagnostic, "Settings", loader)
    monkeypatch.setattr(sys, "argv", ["diagnostic", "--project-ref", PROJECT_REF])
    with pytest.raises(SystemExit) as exit_info:
        diagnostic.main()
    assert exit_info.value.code == 2
    loader.assert_not_called()


def test_diagnostic_rejects_target_mismatch_before_building_clients(settings, monkeypatch, capsys):
    factory = Mock(side_effect=AssertionError("Unexpected client construction"))
    monkeypatch.setattr(diagnostic, "acreate_client", factory)
    monkeypatch.setattr(diagnostic, "Settings", lambda: settings)
    monkeypatch.setattr(sys, "argv", ["diagnostic", "--project-ref", "bbbbbbbbbbbbbbbbbbbb", "--confirm-create-temporary-user"])
    assert diagnostic.main() == 1
    assert "does not match the confirmed project reference" in capsys.readouterr().out
    factory.assert_not_called()


@pytest.mark.parametrize("scenario,expected_calls,code", [
    ("success", ["create", "sign-in", "verify", "verify", "delete", "lookup"], 0),
    ("signin-failed", ["create", "sign-in", "delete", "lookup"], 1),
    ("genuine-provider-failed", ["create", "sign-in", "verify", "delete", "lookup"], 1),
    ("created-mismatch", ["create"], 1),
    ("create-timeout", ["create"], 1),
    ("tampered-accepted", ["create", "sign-in", "verify", "verify", "delete", "lookup"], 1),
    ("cleanup-failed", ["create", "sign-in", "verify", "verify", "delete"], 1),
    ("user-still-present", ["create", "sign-in", "verify", "verify", "delete", "lookup"], 1),
    ("wrong-404", ["create", "sign-in", "verify", "verify", "delete", "lookup"], 1),
    ("lookup-timeout", ["create", "sign-in", "verify", "verify", "delete", "lookup"], 1),
])
def test_diagnostic_scopes_credentials_user_lifecycle_and_output(
    settings, monkeypatch, capsys, scenario, expected_calls, code,
):
    genuine = token_for()
    calls = []
    provider_details = f"untrusted provider detail {PASSWORD_WORD} {REFRESH} {genuine} {PUBLISHABLE} {SECRET} {EMAIL}"
    user = verified_user(
        email=EMAIL, aud="authenticated", created_at="2026-01-01T00:00:00Z", app_metadata={}, user_metadata={},
    )

    async def respond(request):
        assert f"{request.url.scheme}://{request.url.host}" == ORIGIN
        if request.url.path == "/auth/v1/admin/users" and request.method == "POST":
            calls.append("create")
            assert request.headers["apikey"] == SECRET
            body = json.loads(request.content)
            assert body == {"email": EMAIL, "password": f"aA1!{PASSWORD_WORD}", "email_confirm": True}
            if scenario == "create-timeout":
                raise httpx.ReadTimeout(provider_details, request=request)
            if scenario == "created-mismatch":
                return httpx.Response(200, json={**user, "email": "unrelated@example.com"})
            return httpx.Response(200, json=user)
        if request.url.path == "/auth/v1/token" and request.method == "POST":
            calls.append("sign-in")
            assert request.url.params["grant_type"] == "password"
            assert request.headers["apikey"] == PUBLISHABLE
            assert SECRET not in request.headers.values()
            assert json.loads(request.content)["password"] == f"aA1!{PASSWORD_WORD}"
            if scenario == "signin-failed":
                return httpx.Response(400, json={"error_code": "invalid_credentials", "message": provider_details})
            return httpx.Response(200, json={
                "access_token": genuine, "refresh_token": REFRESH, "expires_in": 100, "token_type": "bearer", "user": user,
            })
        if request.url.path == "/auth/v1/user" and request.method == "GET":
            calls.append("verify")
            assert request.headers["apikey"] == PUBLISHABLE
            actual = request.headers["authorization"].removeprefix("Bearer ")
            if calls.count("verify") == 1:
                assert actual == genuine
                if scenario == "genuine-provider-failed":
                    return httpx.Response(503, json={"message": provider_details})
            else:
                assert actual != genuine and actual.rsplit(".", 1)[0] == genuine.rsplit(".", 1)[0]
                if scenario != "tampered-accepted":
                    return httpx.Response(403, json={"error_code": "bad_jwt", "message": provider_details})
            return httpx.Response(200, json=user)
        if request.url.path == f"/auth/v1/admin/users/{USER_ID}" and request.method == "DELETE":
            calls.append("delete")
            assert request.headers["apikey"] == SECRET
            if scenario == "cleanup-failed":
                return httpx.Response(500, json={"message": provider_details})
            return httpx.Response(200, json={})
        if request.url.path == f"/auth/v1/admin/users/{USER_ID}" and request.method == "GET":
            calls.append("lookup")
            assert request.headers["apikey"] == SECRET
            assert not request.url.query and not request.content
            if scenario == "user-still-present":
                return httpx.Response(200, json=user)
            if scenario == "lookup-timeout":
                raise httpx.ReadTimeout(provider_details, request=request)
            code = "validation_failed" if scenario == "wrong-404" else "user_not_found"
            return httpx.Response(404, json={"error_code": code, "message": provider_details})
        pytest.fail("Unexpected diagnostic operation")

    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(respond)

    def mock_client(**kwargs):
        assert kwargs["verify"] is True
        assert kwargs["follow_redirects"] is False
        assert kwargs["trust_env"] is False
        assert kwargs["timeout"] == 5.0
        return original_client(**{**kwargs, "transport": transport})

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)
    monkeypatch.setattr(diagnostic, "Settings", lambda: settings)
    monkeypatch.setattr(diagnostic, "uuid4", lambda: USER_ID)
    monkeypatch.setattr(diagnostic.secrets, "token_urlsafe", lambda _: PASSWORD_WORD)
    monkeypatch.setattr(supabase_auth, "time", lambda: NOW)
    monkeypatch.setattr(sys, "argv", ["diagnostic", "--project-ref", PROJECT_REF, "--confirm-create-temporary-user"])

    assert diagnostic.main() == code
    assert calls == expected_calls
    output = capsys.readouterr().out
    assert MARKER in output
    assert all(value not in output for value in (PASSWORD_WORD, REFRESH, genuine, PUBLISHABLE, SECRET, EMAIL, provider_details))
    if scenario == "success":
        assert "ES256" in output and "Tampered token rejected" in output
        assert "creation confirmed" in output and "Cleanup verified" in output
    if scenario in ("created-mismatch", "create-timeout"):
        assert "creation is unconfirmed" in output
    if scenario == "cleanup-failed":
        assert "Cleanup failed" in output
    if scenario == "genuine-provider-failed":
        assert "Genuine-token verification failed (AuthUnavailable)." in output
        assert "Cleanup verified" in output
    if scenario == "user-still-present":
        assert "Cleanup verification failed" in output
    if scenario in ("wrong-404", "lookup-timeout"):
        assert "Cleanup verification unavailable" in output
