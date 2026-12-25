import json
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import UUID

import httpx
import psycopg
import pytest
from sqlalchemy import URL
from sqlalchemy.exc import IntegrityError

from app.api.auth import ManagerProfile
from app.integrations import supabase_auth
from app.integrations.supabase_auth import AuthenticatedIdentity
from backend.scripts import provision_manager as provision, seed_nexora, verify_manager as verify
from backend.tests.test_authentication import NOW, ORIGIN, OTHER_USER_ID, PUBLISHABLE, SECRET, USER_ID, token_for, verified_user
from backend.tests.test_manager_authorization import ORG_A, ORG_B, PROFILE_A, PROFILE_B, database, profile_row

TARGET = "abcdefghijklmnopqrst"
NAME = "Nexora Demo Manager"
ORG_NAME = "Nexora Technologies"
EMAIL = "nexora-manager@example.test"
PASSWORD = "synthetic-password-never-print"
REFRESH = "synthetic-refresh-never-print"
EXPECTED = ManagerProfile(profile_id=PROFILE_A, organization_id=ORG_A, display_name=NAME,
                          organization_name=ORG_NAME, role="manager")
CONFIRMED_AT = "2026-01-01T00:00:00Z"


def provider_user(**changes):
    return verified_user(email=EMAIL, aud="authenticated", created_at=CONFIRMED_AT,
                         app_metadata={}, user_metadata={"role": "owner", "organization_id": str(ORG_B)},
                         email_confirmed_at=CONFIRMED_AT) | changes


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def block_database(*_args, **_kwargs):
        pytest.fail("Manager provisioning unit tests must not connect to PostgreSQL")

    async def block_network(*_args, **_kwargs):
        pytest.fail("Manager provisioning unit tests must not make live HTTP requests")

    monkeypatch.setattr(psycopg, "connect", block_database)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", block_network)
    monkeypatch.setattr(supabase_auth, "time", lambda: NOW)


@pytest.fixture
def env_config(tmp_path, monkeypatch):
    ca = tmp_path / "trusted.crt"
    ca.touch()
    url = URL.create("postgresql+psycopg", username=f"clientlaunch_migrator.{TARGET}",
                     password="synthetic-migration-password", host="test.pooler.supabase.com", port=5432,
                     database="postgres", query={"sslmode": "verify-full", "sslrootcert": str(ca)})
    env = tmp_path / ".env"
    runtime = url.set(username=f"clientlaunch_runtime.{TARGET}", password="synthetic-runtime-password")
    env.write_text(
        f"CLIENTLAUNCH_SUPABASE_URL={ORIGIN}\n"
        f"CLIENTLAUNCH_SUPABASE_PUBLISHABLE_KEY={PUBLISHABLE}\nCLIENTLAUNCH_SUPABASE_SECRET_KEY={SECRET}\n"
        f"CLIENTLAUNCH_MIGRATION_DATABASE_URL='{url.render_as_string(hide_password=False)}'\n"
        f"CLIENTLAUNCH_RUNTIME_DATABASE_URL='{runtime.render_as_string(hide_password=False)}'\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(provision, "ROOT_ENV", env)
    monkeypatch.setattr(seed_nexora, "ROOT_ENV", env)
    return url, runtime


def provision_args(*flags, target=TARGET, subject=USER_ID):
    return ["--target", target, "--auth-user-id", str(subject), "--display-name", NAME, *flags]


@pytest.mark.parametrize("argv", [[], ["--target", TARGET], provision_args(subject="not-a-uuid"),
                                 provision_args(subject=UUID(int=0)), provision_args("--apply=true")])
def test_provision_rejects_invalid_arguments_before_loading_configuration(monkeypatch, argv):
    load = Mock(side_effect=AssertionError("Unexpected configuration lookup"))
    monkeypatch.setattr(provision, "target_config", load)
    assert provision.main(argv) == 1
    load.assert_not_called()


def test_provision_refuses_wrong_development_target(env_config, monkeypatch, capsys):
    lookup = AsyncMock(side_effect=AssertionError("Unexpected Auth lookup"))
    monkeypatch.setattr(provision, "lookup_manager_identity", lookup)
    assert provision.main(provision_args("--apply", target="z" * 20)) == 1
    assert "project URL does not match" in capsys.readouterr().out
    lookup.assert_not_called()


@pytest.mark.parametrize("path", ["preview", "apply", "not-found", "wrong-id", "anonymous", "unconfirmed",
                                  "missing-email", "missing-anonymous-flag", "sso", "wrong-role", "banned",
                                  "deleted", "redirect", "provider-failed"])
def test_provision_uses_read_only_admin_lookup_and_sanitizes_failures(env_config, monkeypatch, capsys, path):
    url, _ = env_config
    calls = []
    user = provider_user()
    if path == "wrong-id":
        user["id"] = str(OTHER_USER_ID)
    if path == "anonymous":
        user["is_anonymous"] = True
    if path == "unconfirmed":
        user["email_confirmed_at"] = None
    if path == "missing-email":
        user["email"] = None
    if path == "missing-anonymous-flag":
        del user["is_anonymous"]
    if path == "sso":
        user["is_sso_user"] = True
    if path == "wrong-role":
        user["role"] = "service_role"
    if path == "banned":
        user["banned_until"] = "2099-12-31T00:00:00Z"
    if path == "deleted":
        user["deleted_at"] = CONFIRMED_AT

    async def respond(_transport, request):
        calls.append(request.method)
        assert str(request.url) == f"{ORIGIN}/auth/v1/admin/users/{USER_ID}"
        assert request.method == "GET" and not request.content
        assert request.headers["apikey"] == SECRET and PUBLISHABLE not in request.headers.values()
        if path == "not-found":
            return httpx.Response(404, json={"error_code": "user_not_found", "message": SECRET})
        if path == "redirect":
            return httpx.Response(307, headers={"Location": "https://unexpected.example.test"})
        if path == "provider-failed":
            return httpx.Response(500, json={"message": f"unexpected {SECRET} {EMAIL}"})
        return httpx.Response(200, json=user)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    run = Mock(return_value=provision.ProvisionedManager(ORG_A, PROFILE_A, inserted=True) if path == "apply"
               else provision.ProvisionedManager(ORG_A, None))
    monkeypatch.setattr(provision, "provision_profile", run)
    flags = [] if path == "preview" else ["--apply"]
    assert provision.main(provision_args(*flags)) == (0 if path in ("preview", "apply") else 1)
    assert calls == ["GET"]
    if path in ("preview", "apply"):
        run.assert_called_once_with(url, AuthenticatedIdentity(USER_ID), NAME, apply=path == "apply")
    else:
        run.assert_not_called()
    output = capsys.readouterr()
    assert all(value not in output.out + output.err for value in (SECRET, PUBLISHABLE, EMAIL, PASSWORD))
    if path == "preview":
        assert "Read-only preview" in output.out


@pytest.fixture
def transaction(monkeypatch):
    engine = MagicMock()
    context = engine.begin.return_value
    connection = context.__enter__.return_value
    connection.exec_driver_sql.return_value.scalars.return_value.all.return_value = [seed_nexora.SEED_REVISION]
    connection.execute.side_effect = [
        Mock(one=Mock(return_value=("postgres", *([provision.MIGRATOR] * 3)))),
        Mock(all=Mock(return_value=[])),
        Mock(scalar_one=Mock(return_value=PROFILE_A)),
    ]
    connection.scalar.return_value = ORG_A
    monkeypatch.setattr(provision, "create_engine", Mock(return_value=engine))
    monkeypatch.setattr(provision, "verify_tls", Mock())
    return engine, context, connection


def provision_transaction(*, apply):
    return provision.provision_profile(URL.create("postgresql+psycopg", database="postgres"),
                                       AuthenticatedIdentity(USER_ID), NAME, apply=apply)


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("revision", ["1b73a4e2c9d6", "a6f4c8e2b9d1", "e4b7d9a2c6f0", "c3f1a7e9d204", "d6e2b4a8f731"])
def test_real_transaction_logic_applies_only_with_authorization(transaction, apply, revision):
    engine, context, connection = transaction
    connection.exec_driver_sql.return_value.scalars.return_value.all.return_value = [revision]
    result = provision_transaction(apply=apply)
    assert result == provision.ProvisionedManager(ORG_A, PROFILE_A if apply else None, apply)
    statements = [call.args[0] for call in connection.exec_driver_sql.call_args_list]
    assert any(statement.startswith("LOCK TABLE") for statement in statements) is apply
    assert ("READ ONLY" in statements[0]) is not apply
    assert connection.execute.call_count == 2 + int(apply)
    if apply:
        insert = connection.execute.call_args.args[0]
        assert insert.is_insert
        assert insert.compile().params == {
            "organization_id": ORG_A, "auth_user_id": USER_ID, "display_name": NAME,
            "role": "manager", "is_active": True,
        }
    context.__exit__.assert_called_once_with(None, None, None)
    engine.dispose.assert_called_once()


@pytest.mark.parametrize("versions", [[], ["unknown"], ["1b73a4e2c9d6", "a6f4c8e2b9d1"]])
def test_provisioning_rejects_unreviewed_revision_states_before_insert(transaction, versions):
    _, _, connection = transaction
    connection.exec_driver_sql.return_value.scalars.return_value.all.return_value = versions
    with pytest.raises(provision.ManagerError, match="exactly one reviewed compatible database revision"):
        provision_transaction(apply=True)
    connection.scalar.assert_not_called()
    connection.execute.assert_called_once()


@pytest.mark.parametrize("profile", [
    (PROFILE_A, ORG_A, USER_ID, NAME, "manager", True),
    (PROFILE_A, ORG_A, USER_ID, "Changed Name", "manager", True),
    (PROFILE_A, ORG_A, USER_ID, NAME, "manager", False),
    (PROFILE_A, ORG_B, USER_ID, NAME, "manager", True),
    (PROFILE_B, ORG_A, None, NAME, "manager", False),
    (PROFILE_B, ORG_A, OTHER_USER_ID, NAME, "manager", True),
])
def test_replay_or_profile_conflict_leaves_profile_unchanged(transaction, profile):
    _, _, connection = transaction
    identity_result = Mock(one=Mock(return_value=("postgres", *([provision.MIGRATOR] * 3))))
    connection.execute.side_effect = [identity_result, Mock(all=Mock(return_value=[profile]))]
    if profile == (PROFILE_A, ORG_A, USER_ID, NAME, "manager", True):
        assert provision_transaction(apply=True) == provision.ProvisionedManager(ORG_A, PROFILE_A)
    else:
        with pytest.raises(provision.ManagerError, match="existing profile conflicts"):
            provision_transaction(apply=True)
    assert connection.execute.call_count == 2


def test_missing_or_inactive_organization_stops_provisioning(transaction):
    _, _, connection = transaction
    connection.scalar.return_value = None
    with pytest.raises(provision.ManagerError, match="active Nexora"):
        provision_transaction(apply=True)
    organization_query = connection.scalar.call_args.args[0]
    assert "clientlaunch.organizations.is_active IS true" in str(organization_query)
    connection.execute.assert_called_once()


def test_failed_insert_exits_the_transaction_with_error_and_disposes(transaction):
    engine, context, connection = transaction
    error = IntegrityError(None, None, RuntimeError(PASSWORD))
    connection.execute.side_effect = [
        Mock(one=Mock(return_value=("postgres", *([provision.MIGRATOR] * 3)))),
        Mock(all=Mock(return_value=[])), error,
    ]
    with pytest.raises(IntegrityError):
        provision_transaction(apply=True)
    assert context.__exit__.call_args.args[:2] == (IntegrityError, error)
    engine.dispose.assert_called_once()


def test_cli_redacts_unexpected_database_error(env_config, monkeypatch, capsys):
    monkeypatch.setattr(provision, "lookup_manager_identity", AsyncMock(return_value=AuthenticatedIdentity(USER_ID)))
    monkeypatch.setattr(provision, "provision_profile", Mock(side_effect=RuntimeError(PASSWORD + SECRET)))
    assert provision.main(provision_args("--apply")) == 1
    output = capsys.readouterr().out
    assert PASSWORD not in output and SECRET not in output and "read-only preview" in output


def verification_args(*flags):
    return ["--target", TARGET, "--auth-user-id", str(USER_ID), *flags]


@pytest.mark.parametrize("args", [verification_args(), verification_args("--confirm-live"),
                                 verification_args("--confirm-live", "--expect-unlinked", "--profile-id", str(PROFILE_A))])
def test_live_verifier_rejects_missing_confirmation_or_expectations_before_prompt(monkeypatch, args):
    prompt = Mock(side_effect=AssertionError("Unexpected credential prompt"))
    monkeypatch.setattr(verify, "prompt_login", prompt)
    assert verify.main(args) == 1
    prompt.assert_not_called()


def test_live_verifier_rejects_runtime_login_for_different_project(env_config, monkeypatch, capsys):
    _, runtime = env_config
    wrong_runtime = runtime.set(username=f"clientlaunch_runtime.{'z' * 20}")
    monkeypatch.setattr(verify, "business_database_url", Mock(return_value=wrong_runtime))
    prompt = Mock(side_effect=AssertionError("Unexpected credential prompt"))
    monkeypatch.setattr(verify, "prompt_login", prompt)
    assert verify.main(verification_args("--confirm-live", "--expect-unlinked")) == 1
    assert "runtime login does not match" in capsys.readouterr().out
    prompt.assert_not_called()


def test_password_prompt_refuses_insecure_echo_fallback(monkeypatch, capsys):
    from warnings import warn

    monkeypatch.setattr(verify.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: EMAIL)
    monkeypatch.setattr(verify, "getpass", lambda _: warn("echo fallback", verify.GetPassWarning))
    with pytest.raises(provision.ManagerError, match="cannot safely hide"):
        verify.prompt_login()
    assert EMAIL not in capsys.readouterr().out


@pytest.mark.parametrize("scenario", ["linked", "unlinked", "wrong-profile", "wrong-sign-in-subject", "sign-in-failed",
                                      "tampered-accepted"])
def test_verification_runs_actual_fastapi_dependencies_with_mocked_io(
    scenario, env_config, database, monkeypatch, capsys,
):
    rows, queries, _, _ = database
    present = scenario != "unlinked"
    rows[USER_ID] = [profile_row(display_name=NAME, organization_name=ORG_NAME)] if present else []
    token = token_for()
    calls = []

    async def respond(_transport, request):
        assert f"{request.url.scheme}://{request.url.host}" == ORIGIN
        assert request.headers["apikey"] == PUBLISHABLE and SECRET not in request.headers.values()
        if request.url.path == "/auth/v1/token":
            calls.append("sign-in")
            assert request.method == "POST" and request.url.params["grant_type"] == "password"
            assert json.loads(request.content)["password"] == PASSWORD
            if scenario == "sign-in-failed":
                return httpx.Response(400, json={"error_code": "invalid_credentials", "message": PASSWORD})
            user = provider_user(id=str(OTHER_USER_ID)) if scenario == "wrong-sign-in-subject" else provider_user()
            return httpx.Response(200, json={"access_token": token, "refresh_token": REFRESH, "expires_in": 100,
                                            "token_type": "bearer", "user": user})
        assert request.method == "GET" and request.url.path == "/auth/v1/user"
        actual = request.headers["authorization"].removeprefix("Bearer ")
        if actual == token:
            calls.append("genuine")
            return httpx.Response(200, json=provider_user())
        calls.append("tampered")
        assert actual.rsplit(".", 1)[0] == token.rsplit(".", 1)[0]
        if scenario == "tampered-accepted":
            return httpx.Response(200, json=provider_user())
        return httpx.Response(403, json={"error_code": "bad_jwt", "message": token})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    monkeypatch.setattr(verify, "prompt_login", lambda: (EMAIL, PASSWORD))
    profile = PROFILE_B if scenario == "wrong-profile" else PROFILE_A
    options = ["--profile-id", str(profile), "--organization-id", str(ORG_A), "--display-name", NAME] if present else ["--expect-unlinked"]
    assert verify.main(verification_args("--confirm-live", *options)) == (0 if scenario in ("linked", "unlinked") else 1)
    if scenario in ("wrong-sign-in-subject", "sign-in-failed"):
        assert calls == ["sign-in"] and not queries
    else:
        assert calls == (["sign-in", "genuine"] if scenario == "wrong-profile" else ["sign-in", "genuine", "tampered"])
        assert queries[0][1] == USER_ID
    output = capsys.readouterr()
    assert all(secret not in output.out + output.err for secret in (EMAIL, PASSWORD, REFRESH, token, SECRET, PUBLISHABLE))
    if scenario in ("linked", "unlinked"):
        assert "in-process" in output.out and "Tampered bearer: HTTP 401" in output.out


@pytest.mark.parametrize("body, cache_control", [
    (EXPECTED.model_dump(mode="json") | {"organization_name": "Wrong Name"}, "no-store"),
    (EXPECTED.model_dump(mode="json") | {"role": "owner"}, "no-store"),
    (EXPECTED.model_dump(mode="json") | {"secret": SECRET}, "no-store"),
    (EXPECTED.model_dump(mode="json"), "private"),
])
def test_expected_profile_verification_rejects_wrong_body_or_cache_policy(body, cache_control):
    with pytest.raises(provision.ManagerError):
        verify.verify_response(httpx.Response(200, json=body, headers={"Cache-Control": cache_control}), 200, EXPECTED)
