import asyncio
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.api.auth import ManagerProfile
from app.core.config import Settings
from backend.scripts import verify_business as diagnostic
from backend.scripts.provision_manager import ManagerError
from backend.tests.test_authentication import USER_ID

MANAGER = ManagerProfile(profile_id=USER_ID, organization_id=diagnostic.NEXORA_ID,
                         display_name="Alex Morgan", organization_name="Nexora Technologies", role="manager")
TOKEN = "synthetic.claims.signature"


@pytest.mark.parametrize("fault", [None, "manager", "wrong-client", "wrong-capacity", "wrong-skills", "pagination",
                                  "missing-cache", "missing-404", "anonymous-detail", "tampered-list"])
def test_directory_checks_records_pagination_and_credentials(fault, capsys):
    directory = diagnostic.expected_directory()
    calls = []
    credential = f"Bearer {TOKEN}"

    def respond(request):
        path = request.url.path
        bearer = request.headers.get("authorization")
        calls.append((path, bearer))
        headers = {"Cache-Control": "no-store"}
        if bearer != credential:
            if (fault == "anonymous-detail" and bearer is None and path.count("/") == 4
                    or fault == "tampered-list" and bearer is not None and path.endswith("/skills")):
                return httpx.Response(200)
            return httpx.Response(401, headers={"WWW-Authenticate": "Bearer"})
        if path == diagnostic.ME_PATH:
            body = MANAGER.model_dump(mode="json")
            if fault == "manager":
                body["role"] = "other"
            return httpx.Response(200, json=body, headers=headers)
        resource, *identifier = path.removeprefix("/api/v1/").split("/")
        rows = directory[resource]
        if identifier:
            row = next((item for item in rows if item["id"] == identifier[0]), None)
            if row is None:
                return httpx.Response(403 if fault == "missing-404" else 404,
                                      json={"detail": "Resource not found."})
            row = dict(row)
            if resource == "employees":
                slugs = ["computer-vision", "deep-learning", "machine-learning", "python"]
                row["skills"] = [item for slug in slugs for item in directory["skills"] if item["slug"] == slug]
                if fault == "wrong-skills":
                    row["skills"].pop()
            elif fault == "wrong-client":
                row["contact_verified_at"] = "2025-01-01T00:00:00Z"
            return httpx.Response(200, json=row, headers=headers)
        offset = int(request.url.params.get("offset", 0))
        limit = int(request.url.params["limit"])
        items = [dict(row) for row in rows[offset:offset + limit]]
        if fault == "wrong-capacity" and resource == "employees":
            items[0]["weekly_capacity_minutes"] = "2400"
        if fault == "pagination" and offset == 2:
            items.reverse()
        if fault == "missing-cache":
            headers.clear()
        return httpx.Response(200, headers=headers, json={
            "items": items, "limit": limit, "offset": offset, "has_more": offset + limit < len(rows),
        })

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://test") as client:
            await diagnostic.check_directory(client, TOKEN, MANAGER)

    if fault:
        with pytest.raises(ManagerError):
            asyncio.run(exercise())
    else:
        assert asyncio.run(exercise()) is None
        assert sum(bearer is None for _, bearer in calls) == 5
        assert sum(bearer == f"Bearer {diagnostic.tamper_token(TOKEN)}" for _, bearer in calls) == 5
    output = capsys.readouterr().out
    assert TOKEN not in output and "contact_email" not in output


def test_cli_stops_before_prompt_for_unverified_target(monkeypatch):
    validate = Mock(side_effect=ManagerError("Target mismatch."))
    prompt = Mock(side_effect=AssertionError("Unexpected prompt"))
    monkeypatch.setattr(diagnostic, "verified_runtime_settings", validate)
    monkeypatch.setattr(diagnostic, "prompt_login", prompt)
    args = ["--target", "abcdefghijklmnopqrst", "--auth-user-id", str(USER_ID), "--profile-id", str(USER_ID)]
    assert diagnostic.main(args) == 1
    validate.assert_not_called()
    assert diagnostic.main([*args, "--confirm-live"]) == 1
    validate.assert_called_once()
    prompt.assert_not_called()


def test_diagnostic_runs_the_real_health_route_before_sign_in(monkeypatch, capsys):
    sign_in = AsyncMock(return_value=TOKEN)
    check = AsyncMock()
    monkeypatch.setattr(diagnostic, "sign_in", sign_in)
    monkeypatch.setattr(diagnostic, "prompt_login", lambda: ("synthetic@example.test", "synthetic-secret"))
    monkeypatch.setattr(diagnostic, "check_directory", check)
    asyncio.run(diagnostic.run(Settings(_env_file=None), USER_ID, MANAGER))
    assert check.call_args.args[1:] == (TOKEN, MANAGER)
    output = capsys.readouterr().out
    assert "Public health: HTTP 200" in output
    assert all(secret not in output for secret in (TOKEN, "synthetic@example.test", "synthetic-secret"))
