from collections import deque
from datetime import UTC, datetime
from threading import get_ident
from unittest.mock import Mock
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Engine, IteratorResult
from sqlalchemy.engine.result import SimpleResultMetaData
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.db import session as runtime_db
from app.main import create_app
from backend.tests.test_authentication import PUBLISHABLE, SECRET, USER_ID
from backend.tests.test_manager_authorization import (
    FRONTEND_ORIGIN, ORG_A, ORG_B, assert_closed, auth_provider, bearer, offline, profile_row, settings,
)

API = "/api/v1"
CLIENT_ID = UUID(int=1)
EMPLOYEE_ID = UUID(int=2)
SKILL_ID = UUID(int=3)
FOREIGN_ID = UUID(int=4)
MISSING_ID = UUID(int=5)
CLIENT = {
    "id": CLIENT_ID, "code": "CLT-001", "name": "Synthetic Client", "contact_name": "Fictional Contact",
    "contact_email": "contact@example.test", "contact_verified_at": datetime(2026, 1, 1, tzinfo=UTC), "is_active": True,
}
EMPLOYEE = {"id": EMPLOYEE_ID, "code": "EMP-001", "display_name": "Synthetic Employee",
            "weekly_capacity_minutes": 2100, "is_active": True}
SKILL = {"id": SKILL_ID, "slug": "python", "name": "Python"}


@pytest.fixture
def database(monkeypatch):
    profiles = {USER_ID: [profile_row()]}
    results = deque()
    auth_queries = []
    business_queries = []
    engine = Mock(spec=Engine)
    open_engine = Mock(return_value=engine)
    monkeypatch.setattr(runtime_db, "create_runtime_engine", open_engine)

    def execute(session, statement):
        assert statement.is_select
        if not session.in_transaction():
            session.begin()
        compiled = statement.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        if "FROM clientlaunch.profiles" in sql:
            auth_queries.append(session)
            rows = profiles.get(compiled.params["auth_user_id_1"], [])
        else:
            business_queries.append((session, sql, compiled.params, get_ident()))
            assert results, "Unexpected extra business SELECT"
            rows = results.popleft()
        if isinstance(rows, Exception):
            raise rows
        columns = list(statement.selected_columns.keys())
        return IteratorResult(SimpleResultMetaData(columns), iter(tuple(row[column] for column in columns) for row in rows))

    monkeypatch.setattr(Session, "execute", execute)
    yield profiles, results, auth_queries, business_queries, open_engine
    assert not results
    for session in {*auth_queries, *(call[0] for call in business_queries)}:
        assert_closed(session)
    if open_engine.called:
        open_engine.assert_called_once()
        engine.dispose.assert_called_once()


def response_record(row):
    return {key: str(value) if isinstance(value, UUID) else value for key, value in row.items()}


@pytest.mark.parametrize("path, table, ordering, row", [
    ("/clients", "clients", "name", {**CLIENT, "contact_verified_at": None}),
    ("/employees", "employees", "display_name", EMPLOYEE),
    ("/skills", "skills", "slug", SKILL),
])
def test_lists_have_typed_results_and_deterministic_scoped_pagination(
    settings, auth_provider, database, path, table, ordering, row,
):
    _, results, auth_queries, business_queries, _ = database
    results.append([row, {**row, "id": UUID(int=10)}])
    headers = {**bearer(organization_id=str(ORG_B)), "X-Organization-ID": str(ORG_B), "Origin": FRONTEND_ORIGIN}
    with TestClient(create_app(settings)) as client:
        response = client.get(f"{API}{path}", headers=headers,
                              params={"limit": 1, "offset": 4, "organization_id": str(ORG_B)})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["access-control-allow-origin"] == FRONTEND_ORIGIN
    assert response.json() == {"items": [response_record(row)], "limit": 1, "offset": 4, "has_more": True}
    [(_, sql, params, _)] = business_queries
    assert f"WHERE clientlaunch.{table}.organization_id = " in sql
    assert f"ORDER BY clientlaunch.{table}.{ordering}, clientlaunch.{table}.id" in sql
    assert params == {"organization_id_1": ORG_A, "param_1": 2, "param_2": 4}
    assert len(auth_queries) == 1
    auth_provider.assert_called_once()


@pytest.mark.parametrize("table", ["clients", "employees"])
def test_active_only_default_and_opt_in_to_inactive_records(settings, auth_provider, database, table):
    _, results, _, business_queries, _ = database
    row = {**CLIENT, "contact_verified_at": None} if table == "clients" else EMPLOYEE
    inactive = {**row, "id": UUID(int=20), "is_active": False}
    results.extend([[row], [row, inactive]])
    with TestClient(create_app(settings)) as client:
        default = client.get(f"{API}/{table}", headers=bearer())
        all_records = client.get(f"{API}/{table}?include_inactive=true", headers=bearer())
    assert default.json() == {"items": [response_record(row)], "limit": 25, "offset": 0, "has_more": False}
    assert all_records.json()["items"] == [response_record(row), response_record(inactive)]
    [(_, active_sql, default_params, _), (_, full_sql, _, _)] = business_queries
    assert f"clientlaunch.{table}.is_active IS true" in active_sql
    assert f"clientlaunch.{table}.is_active IS true" not in full_sql
    assert default_params == {"organization_id_1": ORG_A, "param_1": 26, "param_2": 0}


@pytest.mark.parametrize("query", ["limit=0", "limit=101", "offset=-1", "offset=10001", "limit=abc"])
def test_outside_pagination_bounds_returns_422(settings, auth_provider, database, query):
    _, _, _, business_queries, _ = database
    with TestClient(create_app(settings)) as client:
        response = client.get(f"{API}/clients?{query}", headers=bearer())
    assert response.status_code == 422
    assert not business_queries


def test_largest_supported_page_and_offset(settings, auth_provider, database):
    _, results, _, business_queries, _ = database
    results.append([])
    with TestClient(create_app(settings)) as client:
        response = client.get(f"{API}/skills?limit=100&offset=10000", headers=bearer())
    assert response.json() == {"items": [], "limit": 100, "offset": 10000, "has_more": False}
    assert business_queries[0][2] == {"organization_id_1": ORG_A, "param_1": 101, "param_2": 10_000}


def test_client_detail_uses_scope_and_id_and_serializes_contact(settings, auth_provider, database):
    _, results, _, business_queries, _ = database
    results.append([{**CLIENT, "is_active": False}])
    with TestClient(create_app(settings)) as client:
        response = client.get(f"{API}/clients/{CLIENT_ID}", headers=bearer(), params={"organization_id": ORG_B})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == response_record({**CLIENT, "contact_verified_at": "2026-01-01T00:00:00Z", "is_active": False})
    [(_, sql, params, _)] = business_queries
    assert "WHERE clientlaunch.clients.organization_id = " in sql and "AND clientlaunch.clients.id = " in sql
    assert params == {"organization_id_1": ORG_A, "id_1": CLIENT_ID}


@pytest.mark.parametrize("skills", [[SKILL], []])
def test_employee_detail_loads_skills_with_one_composite_scoped_join(settings, auth_provider, database, skills):
    _, results, _, business_queries, _ = database
    results.extend([[EMPLOYEE], skills])
    with TestClient(create_app(settings)) as client:
        response = client.get(f"{API}/employees/{EMPLOYEE_ID}", headers=bearer())
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {**response_record(EMPLOYEE), "skills": [response_record(skill) for skill in skills]}
    [(first_session, employee_sql, employee_params, first_thread), (skill_session, skill_sql, skill_params, skill_thread)] = business_queries
    assert first_session is skill_session and first_thread == skill_thread
    assert "WHERE clientlaunch.employees.organization_id = " in employee_sql and "AND clientlaunch.employees.id = " in employee_sql
    assert employee_params == {"organization_id_1": ORG_A, "id_1": EMPLOYEE_ID}
    assert "clientlaunch.skills.organization_id = clientlaunch.employee_skills.organization_id" in skill_sql
    assert "clientlaunch.skills.id = clientlaunch.employee_skills.skill_id" in skill_sql
    assert "WHERE clientlaunch.employee_skills.organization_id = " in skill_sql
    assert "AND clientlaunch.employee_skills.employee_id = " in skill_sql
    assert "ORDER BY clientlaunch.skills.slug, clientlaunch.skills.id" in skill_sql
    assert skill_params == {"organization_id_1": ORG_A, "employee_id_1": EMPLOYEE_ID}


@pytest.mark.parametrize("resource", ["clients", "employees"])
def test_foreign_and_missing_ids_have_the_same_404(settings, auth_provider, database, resource):
    _, results, _, business_queries, _ = database
    results.extend([[], []])
    with TestClient(create_app(settings)) as client:
        foreign = client.get(f"{API}/{resource}/{FOREIGN_ID}", headers={**bearer(), "X-Organization-ID": str(ORG_B)})
        missing = client.get(f"{API}/{resource}/{MISSING_ID}", headers=bearer())
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json() == missing.json() == {"detail": "Resource not found."}
    assert foreign.headers["cache-control"] == missing.headers["cache-control"] == "no-store"
    assert [call[2] for call in business_queries] == [
        {"organization_id_1": ORG_A, "id_1": resource_id} for resource_id in (FOREIGN_ID, MISSING_ID)
    ]


@pytest.mark.parametrize("path", ["/clients", f"/clients/{CLIENT_ID}", "/employees", f"/employees/{EMPLOYEE_ID}", "/skills"])
def test_all_business_endpoints_require_current_manager_authorization(settings, auth_provider, database, path):
    profiles, _, auth_queries, business_queries, open_engine = database
    with TestClient(create_app(settings)) as client:
        assert client.get(f"{API}{path}").status_code == 401
        assert client.get(f"{API}{path}", headers={"Authorization": "Bearer a.b"}).status_code == 401
        open_engine.assert_not_called()
        profiles[USER_ID] = []
        assert client.get(f"{API}{path}", headers=bearer()).status_code == 403
        profiles[USER_ID] = [profile_row(profile_active=False)]
        assert client.get(f"{API}{path}", headers=bearer()).status_code == 403
    assert len(auth_queries) == 2 and auth_queries[0] is not auth_queries[1]
    assert auth_provider.call_count == 2
    assert not business_queries


def test_business_query_error_is_sanitized_and_releases_session(settings, auth_provider, database, caplog):
    _, results, _, business_queries, _ = database
    details = ("postgresql://synthetic-password@example.test/postgres", "SELECT internal_details")
    results.extend([[EMPLOYEE], OperationalError(details[1], {}, RuntimeError(details[0]))])
    with TestClient(create_app(settings)) as client:
        response = client.get(f"{API}/employees/{EMPLOYEE_ID}", headers={**bearer(), "Origin": FRONTEND_ORIGIN})
    assert response.status_code == 503
    assert response.json() == {"detail": "Application database unavailable."}
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["access-control-allow-origin"] == FRONTEND_ORIGIN
    assert all(value not in response.text + caplog.text for value in (*details, PUBLISHABLE, SECRET))
    assert len(business_queries) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_business_reads_use_a_worker_and_public_health_and_profile_still_work(settings, auth_provider, database):
    _, results, auth_queries, business_queries, open_engine = database
    results.append([])
    app = create_app(settings)
    loop_thread = get_ident()
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        assert (await client.get(f"{API}/health")).json() == {"app_name": app.title, "status": "healthy"}
        open_engine.assert_not_called()
        me = await client.get(f"{API}/auth/me", headers=bearer())
        listed = await client.get(f"{API}/skills", headers=bearer())
        assert_closed(business_queries[0][0])
    assert me.status_code == listed.status_code == 200
    assert me.headers["cache-control"] == "no-store"
    assert me.json()["organization_id"] == str(ORG_A)
    assert len(auth_queries) == 2 and auth_queries[1] is not business_queries[0][0]
    assert business_queries[0][3] != loop_thread
