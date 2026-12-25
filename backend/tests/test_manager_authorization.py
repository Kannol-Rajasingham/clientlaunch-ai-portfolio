import asyncio
from threading import Barrier, get_ident
from unittest.mock import Mock
from uuid import UUID

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Engine, IteratorResult, URL
from sqlalchemy.engine.result import SimpleResultMetaData
from sqlalchemy.exc import InvalidRequestError, OperationalError
from sqlalchemy.orm import Session

from app.api import authentication
from app.core.config import Settings
from app.db import session as runtime_db
from app.db.authorization import resolve_manager_context
from app.integrations import supabase_auth
from app.main import create_app
from backend.tests.test_authentication import NOW, ORIGIN, OTHER_USER_ID, PUBLISHABLE, SECRET, USER_ID, token_for, verified_user

ME = "/api/v1/auth/me"
FRONTEND_ORIGIN = "https://clientlaunch-web.example.test"
ORG_A = UUID("e06957b8-b285-4c2a-ad6a-ccc241245c0b")
ORG_B = UUID("34c43fcd-156e-413a-aab0-5728d6bd24d8")
PROFILE_A = UUID("526ed1e8-0c91-4fbd-88b4-1ac454a4436a")
PROFILE_B = UUID("6e910511-5ecc-4ab7-98ab-0cb9cbc0c0bf")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def block_database(*_args, **_kwargs):
        pytest.fail("Authorization unit tests must not open a PostgreSQL connection")

    async def block_network(*_args, **_kwargs):
        pytest.fail("Authorization unit tests must not make live HTTP requests")

    monkeypatch.setattr(psycopg, "connect", block_database)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", block_network)
    monkeypatch.setattr(supabase_auth, "time", lambda: NOW)


@pytest.fixture
def settings():
    return Settings(
        _env_file=None, supabase_url=ORIGIN, supabase_publishable_key=PUBLISHABLE, supabase_secret_key=SECRET,
        runtime_database_url=None, database_url="synthetic-operator-dsn", migration_database_url="synthetic-migration-dsn",
        cors_allowed_origins=(FRONTEND_ORIGIN,),
    )


@pytest.fixture
def auth_provider(monkeypatch):
    def respond(request):
        assert str(request.url) == f"{ORIGIN}/auth/v1/user"
        require_subject = request.headers["authorization"].removeprefix("Bearer ")
        subject = OTHER_USER_ID if require_subject == token_for(OTHER_USER_ID) else USER_ID
        return httpx.Response(200, json=verified_user(subject, email="synthetic@example.test"))

    handler = Mock(side_effect=respond)
    transport = httpx.MockTransport(handler)

    async def verify(settings, token):
        return await supabase_auth.verify_access_token(settings, token, transport=transport)

    monkeypatch.setattr(authentication, "verify_access_token", verify)
    return handler


def profile_row(subject=USER_ID, profile=PROFILE_A, org=ORG_A, **changes):
    return {
        "auth_user_id": subject, "profile_id": profile, "organization_id": org,
        "display_name": "Synthetic Manager", "role": "manager", "profile_active": True,
        "joined_organization_id": org, "organization_name": "Synthetic Organization", "organization_active": True,
        **changes,
    }


def bearer(user_id=USER_ID, **claims):
    return {"Authorization": f"Bearer {token_for(user_id, **claims)}"}


@pytest.fixture
def database(monkeypatch):
    rows = {USER_ID: [profile_row()], OTHER_USER_ID: [profile_row(OTHER_USER_ID, PROFILE_B, ORG_B)]}
    queries = []
    engine = Mock(spec=Engine)
    engine_factory = Mock(return_value=engine)
    monkeypatch.setattr(runtime_db, "create_runtime_engine", engine_factory)

    def execute(session, statement):
        # Exercise the real Session context and transaction lifecycle without a database connection.
        session.begin()
        compiled = statement.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        assert (
            "FROM clientlaunch.profiles LEFT OUTER JOIN clientlaunch.organizations "
            "ON clientlaunch.organizations.id = clientlaunch.profiles.organization_id"
        ) in sql
        assert "WHERE clientlaunch.profiles.auth_user_id = " in sql
        assert "LIMIT " in sql and compiled.params["param_1"] == 2
        subject = compiled.params["auth_user_id_1"]
        queries.append((session, subject, get_ident()))
        data = rows.get(subject, [])
        if isinstance(data, Exception):
            raise data
        columns = list(statement.selected_columns.keys())
        return IteratorResult(SimpleResultMetaData(columns), iter(tuple(row[column] for column in columns) for row in data))

    monkeypatch.setattr(Session, "execute", execute)
    return rows, queries, engine, engine_factory


def assert_closed(session):
    assert not session.in_transaction()
    with pytest.raises(InvalidRequestError, match="permanently closed"):
        session.begin()


@pytest.mark.parametrize("subject", [None, UUID(int=0)])
def test_unusable_subject_is_denied_before_query(subject):
    session = Mock(spec=Session)
    assert resolve_manager_context(session, supabase_auth.AuthenticatedIdentity(subject)) is None
    session.execute.assert_not_called()


def test_me_uses_database_identity_and_returns_only_approved_fields(settings, auth_provider, database):
    _, queries, engine, engine_factory = database
    headers = {
        **bearer(organization_id=str(ORG_B), user_metadata={"organization_id": str(ORG_B), "role": "owner"}),
        "X-Organization-ID": str(ORG_B),
    }
    with TestClient(create_app(settings)) as client:
        engine_factory.assert_not_called()
        response = client.get(ME, headers=headers, params={"organization_id": str(ORG_B)})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "profile_id": str(PROFILE_A), "organization_id": str(ORG_A), "display_name": "Synthetic Manager",
        "role": "manager", "organization_name": "Synthetic Organization",
    }
    assert all(value not in response.text for value in (str(USER_ID), str(ORG_B), PUBLISHABLE, SECRET, headers["Authorization"]))
    auth_provider.assert_called_once()
    engine_factory.assert_called_once_with(settings)
    engine.dispose.assert_called_once()
    [(session, subject, _)] = queries
    assert subject == USER_ID
    assert_closed(session)


@pytest.mark.parametrize("headers,provider_status,expected", [
    ({}, 200, 401), ({"Authorization": "Bearer a.b"}, 200, 401),
    (bearer(), 403, 401), (bearer(), 503, 503),
])
def test_authentication_failure_never_initializes_the_runtime_database(
    settings, auth_provider, database, headers, provider_status, expected,
):
    _, queries, engine, engine_factory = database
    auth_provider.side_effect = lambda _: httpx.Response(provider_status, json={"error_code": "bad_jwt"})
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/v1/health").status_code == 200
        response = client.get(ME, headers={**headers, "Origin": FRONTEND_ORIGIN})
    assert response.status_code == expected
    assert response.headers["access-control-allow-origin"] == FRONTEND_ORIGIN
    assert response.headers.get("www-authenticate") == ("Bearer" if expected == 401 else None)
    assert not queries
    engine_factory.assert_not_called()
    engine.dispose.assert_not_called()


@pytest.mark.parametrize("matches", [
    [], [profile_row(auth_user_id=None)], [profile_row(profile_active=False)],
    [profile_row(organization_active=False)], [profile_row(role="administrator")],
    [profile_row(joined_organization_id=None, organization_name=None, organization_active=None)],
    [profile_row(joined_organization_id=ORG_B)], [profile_row(auth_user_id=OTHER_USER_ID)],
    [profile_row(), profile_row(profile=PROFILE_B)],
    [profile_row(), profile_row(profile=PROFILE_B, joined_organization_id=None)],
], ids=[
    "missing", "unlinked", "inactive-profile", "inactive-organization", "wrong-role",
    "missing-organization", "mismatched-organization", "mismatched-subject", "duplicate", "duplicate-with-orphan",
])
def test_invalid_application_identities_are_denied_uniformly(settings, auth_provider, database, matches):
    rows, queries, _, _ = database
    rows[USER_ID] = matches
    with TestClient(create_app(settings)) as client:
        response = client.get(ME, headers=bearer())
    assert response.status_code == 403
    assert response.json() == {"detail": "Application access denied."}
    auth_provider.assert_called_once()
    assert_closed(queries[0][0])


def test_missing_runtime_credentials_return_503_without_operator_fallback(settings, auth_provider):
    with TestClient(create_app(settings)) as client:
        response = client.get(ME, headers=bearer())
        assert client.get("/api/v1/health").status_code == 200
    assert response.status_code == 503
    assert response.json() == {"detail": "Application database unavailable."}


def test_runtime_connection_failure_is_sanitized(settings, auth_provider, tmp_path, monkeypatch, caplog):
    ca = tmp_path / "root.crt"
    ca.touch()
    password = "synthetic-runtime-password"
    url = URL.create(
        "postgresql+psycopg", username="clientlaunch_runtime.abcdefghijklmnopqrst", password=password,
        host="example.pooler.supabase.com", port=5432, database="postgres",
        query={"sslmode": "verify-full", "sslrootcert": str(ca)},
    )
    settings.runtime_database_url = SecretStr(url.render_as_string(hide_password=False))
    connect = Mock(side_effect=psycopg.OperationalError(password))
    monkeypatch.setattr(psycopg, "connect", connect)
    with TestClient(create_app(settings)) as client:
        response = client.get(ME, headers=bearer())
    assert response.status_code == 503
    assert response.json() == {"detail": "Application database unavailable."}
    assert password not in response.text + caplog.text
    connect.assert_called_once()
    assert connect.call_args.kwargs["user"] == url.username


def test_database_failure_releases_session_and_hides_details(settings, auth_provider, database, caplog):
    rows, queries, _, _ = database
    details = ("postgresql://synthetic-secret@example.test/test", "SELECT secret", str(USER_ID))
    rows[USER_ID] = OperationalError(details[1], {"auth_id": details[2]}, RuntimeError(details[0]))
    with TestClient(create_app(settings)) as client:
        response = client.get(ME, headers={**bearer(), "Origin": FRONTEND_ORIGIN})
    assert response.status_code == 503
    assert response.headers["access-control-allow-origin"] == FRONTEND_ORIGIN
    assert response.json() == {"detail": "Application database unavailable."}
    assert all(value not in response.text + caplog.text for value in details)
    assert_closed(queries[0][0])


def test_each_request_rereads_authorization(settings, auth_provider, database):
    rows, queries, _, engine_factory = database
    headers = {**bearer(), "Origin": FRONTEND_ORIGIN}
    with TestClient(create_app(settings)) as client:
        allowed = client.get(ME, headers=headers)
        rows[USER_ID] = [profile_row(profile_active=False)]
        denied = client.get(ME, headers=headers)
    assert allowed.status_code == 200
    assert allowed.headers["access-control-allow-origin"] == FRONTEND_ORIGIN
    assert denied.status_code == 403
    assert denied.headers["access-control-allow-origin"] == FRONTEND_ORIGIN
    assert auth_provider.call_count == 2
    engine_factory.assert_called_once()
    assert len({entry[0] for entry in queries}) == 2
    for session, _, _ in queries:
        assert_closed(session)


def test_concurrent_requests_use_distinct_worker_sessions_and_scope(settings, auth_provider, database, monkeypatch):
    _, queries, engine, engine_factory = database
    execute = Session.execute
    barrier = Barrier(2, timeout=3)

    def simultaneous_execute(session, statement):
        barrier.wait()
        return execute(session, statement)

    monkeypatch.setattr(Session, "execute", simultaneous_execute)
    app = create_app(settings)

    async def exercise():
        loop_thread = get_ident()
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            replies = await asyncio.gather(client.get(ME, headers=bearer()), client.get(ME, headers=bearer(OTHER_USER_ID)))
        return loop_thread, replies

    loop_thread, responses = asyncio.run(exercise())
    assert [response.status_code for response in responses] == [200, 200]
    assert [response.json()["organization_id"] for response in responses] == [str(ORG_A), str(ORG_B)]
    assert {subject for _, subject, _ in queries} == {USER_ID, OTHER_USER_ID}
    assert len({session for session, _, _ in queries}) == 2
    assert len({thread for _, _, thread in queries}) == 2
    assert all(thread != loop_thread for _, _, thread in queries)
    engine_factory.assert_called_once()
    engine.dispose.assert_called_once()
    for session, _, _ in queries:
        assert_closed(session)
