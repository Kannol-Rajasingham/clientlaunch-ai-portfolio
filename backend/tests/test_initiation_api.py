import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import UTC, datetime
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from httpx2 import MockTransport as SDKTransport, Response as SDKResponse
from langsmith.run_helpers import get_tracing_context

from app.api import authentication, authorization, initiations
from app.contract_analysis import workflow
from app.contract_analysis.schemas import AnalysisFailure, AnalysisSuccess, ManagerInputsV1, TrustedSourceV1
from app.core.config import Settings
from app.db.authorization import ManagerContext
from app.db.contract_records import ContractError
from app.integrations import supabase_auth
from app.integrations.gemini import create_gemini_model
from app.main import create_app
from app.pdf_parser import parse_pdf
from backend.scripts.synthetic_sows import synthetic_sows
from backend.tests.contract_analysis_labels import labelled_candidate
from backend.tests.contract_analysis_responses import span_candidate
from backend.tests.test_authentication import NOW, ORIGIN, PUBLISHABLE, USER_ID, token_for, verified_user

PATH = "/api/v1/initiations"
FRONTEND = "https://clientlaunch-web.example.test"


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    def denied(*_args, **_kwargs):
        pytest.fail("Initiation API unit tests must stay offline.")
    monkeypatch.setattr(psycopg, "connect", denied)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", denied)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", denied)


@pytest.fixture
def api(monkeypatch):
    manager = ManagerContext(USER_ID, uuid4(), uuid4(), "Synthetic Manager", "manager", "Synthetic")
    row = SimpleNamespace(id=uuid4(), client_id=uuid4(), sow_version_id=uuid4(), requested_start=None,
                          requested_deadline=None, workflow_status="draft", stage="contract", pending_action=None,
                          advance_attempts=0, advance_id=None, advance_started_at=None, last_error_code=None,
                          created_at=datetime.now(UTC), updated_at=datetime.now(UTC))
    handler = Mock(return_value=httpx.Response(200, json=verified_user(USER_ID)))
    transport = httpx.MockTransport(handler)

    async def verify(settings, token):
        return await supabase_auth.verify_access_token(settings, token, transport=transport)

    session_context = nullcontext(Mock())
    monkeypatch.setattr(authentication, "verify_access_token", verify)
    monkeypatch.setattr(supabase_auth, "time", lambda: NOW)
    monkeypatch.setattr(authorization.RuntimeDatabase, "session_factory", lambda self: lambda: session_context)
    authorize = Mock(return_value=manager)
    monkeypatch.setattr(authorization, "resolve_manager_context", authorize)
    records = Mock()
    records.create_with_status.return_value = (row, True)
    records.list.return_value = ([row], True)
    records.get_status.return_value = (row, None)
    records.get.return_value = row
    monkeypatch.setattr(initiations, "_records", Mock(return_value=records))
    settings = Settings(_env_file=None, cors_allowed_origins=(FRONTEND,), supabase_url=ORIGIN,
                        supabase_publishable_key=PUBLISHABLE)
    with TestClient(create_app(settings)) as client:
        yield client, manager, row, records, authorize, {"Authorization": "Bearer " + token_for(USER_ID)}


def test_create_list_detail_key_and_replay(api):
    client, manager, row, records, _, auth = api
    headers = {**auth, "Idempotency-Key": str(uuid4())}
    payload = {"client_id": str(row.client_id), "sow_version_id": str(row.sow_version_id)}
    created = client.post(PATH, headers=headers, json=payload)
    assert created.status_code == 201 and created.headers["location"] == f"{PATH}/{row.id}"
    assert created.headers["cache-control"] == "no-store"
    assert "organization_id" not in created.json() and "created_by" not in created.json()
    assert initiations._records.call_args.args[1] == manager
    records.create_with_status.return_value = (row, False)
    assert client.post(PATH, headers=headers, json=payload).status_code == 200
    assert client.get(PATH + "?limit=1&offset=2", headers=auth).json() == {
        "items": [created.json()], "has_more": True, "limit": 1, "offset": 2,
    }
    assert client.get(f"{PATH}/{row.id}", headers=auth).json()["current_revision_id"] is None
    invalid = client.post(PATH, headers=auth, json=payload)
    assert invalid.status_code == 400 and invalid.json() == {"detail": {"code": "initiation_key_required"}}
    assert client.post(PATH, headers=headers, json=payload | {"organization_id": str(uuid4())}).status_code == 422
    assert client.post(PATH, headers=headers, json=payload | {"extra": "x" * 5000}).status_code == 413
    records.create_with_status.side_effect = ContractError("idempotency_conflict")
    assert client.post(PATH, headers=headers, json=payload).status_code == 409


def test_create_accepts_calendar_dates_without_coercion(api):
    client, _, row, records, _, auth = api
    headers = {**auth, "Idempotency-Key": str(uuid4())}
    payload = {"client_id": str(row.client_id), "sow_version_id": str(row.sow_version_id)}
    for invalid in (0, "0", True, "2027-01-01T00:00:00", "2027-02-29", "20270101"):
        response = client.post(PATH, headers=headers, json=payload | {"requested_start": invalid})
        assert response.status_code == 422 and response.json() == {"detail": {"code": "invalid_request"}}
        assert response.headers["cache-control"] == "no-store"
    records.create_with_status.assert_not_called()
    assert client.post(PATH, headers=headers, json=payload | {"requested_deadline": "2028-02-29"}).status_code == 201
    assert records.create_with_status.call_args.kwargs["requested_deadline"].isoformat() == "2028-02-29"


def test_revision_history_returns_only_scoped_metadata(api):
    client, manager, row, records, _, auth = api
    identity, created = uuid4(), datetime(2027, 1, 1, tzinfo=UTC)
    records.list_revisions.return_value = ([(identity, 2, "manager_edit", created)], True)
    url = f"{PATH}/{row.id}/revisions?limit=1&offset=1"
    assert client.get(url).status_code == 401
    records.list_revisions.assert_not_called()
    response = client.get(url, headers=auth | {"Origin": FRONTEND})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.headers["access-control-allow-origin"] == FRONTEND
    assert response.json() == {
        "items": [{"id": str(identity), "revision_no": 2, "source": "manager_edit", "created_at": "2027-01-01T00:00:00Z"}],
        "limit": 1, "offset": 1, "has_more": True,
    }
    records.list_revisions.assert_called_once_with(row.id, 1, 1)
    assert initiations._records.call_args.args[1] == manager


def test_auth_errors_scope_and_cors(api):
    client, _, row, records, authorize, auth = api
    assert client.get(PATH).status_code == 401
    assert client.get(PATH, headers={"Authorization": "Bearer untrusted"}).status_code == 401
    expired = token_for(USER_ID, exp=NOW - 10)
    assert client.get(PATH, headers={"Authorization": f"Bearer {expired}"}).status_code == 401
    authorize.return_value = None
    forbidden = client.get(PATH, headers=auth)
    assert forbidden.status_code == 403 and forbidden.headers["cache-control"] == "no-store"
    authorize.side_effect = lambda *_: api[1]
    records.get_status.side_effect = ContractError("initiation_not_found")
    assert client.get(f"{PATH}/{row.id}", headers=auth).json() == {"detail": {"code": "not_found"}}
    base = {"Origin": FRONTEND, "Access-Control-Request-Method": "POST"}
    assert client.options(PATH, headers=base | {"Access-Control-Request-Headers": "authorization,idempotency-key"}).is_success
    assert client.options(f"{PATH}/{row.id}/start", headers=base | {"Access-Control-Request-Headers": "authorization"}).is_success
    assert not client.options(f"{PATH}/{row.id}", headers=base).is_success


def test_actions_and_polling_conflicts(api, monkeypatch):
    client, _, row, records, _, auth = api
    execute = Mock(side_effect=ContractError("execution_busy"))
    monkeypatch.setattr(initiations, "execute_contract", execute)
    run_path = f"{PATH}/{row.id}"
    response = client.post(run_path + "/start", headers=auth, json={"expected_attempt": 0})
    assert response.status_code == 409 and response.headers["location"] == run_path
    assert response.json() == {"detail": {"code": "execution_busy"}}
    assert execute.call_args.kwargs["operation"] == "start"
    abandoned = uuid4()
    execute.side_effect = ContractError("stale_execution_claim")
    assert client.post(run_path + "/retry", headers=auth,
                       json={"expected_attempt": 1, "abandoned_advance_id": str(abandoned)}).status_code == 409
    assert execute.call_args.kwargs["abandoned_advance_id"] == abandoned
    assert client.post(run_path + "/retry", headers=auth, json={"expected_attempt": True}).status_code == 422
    records.get_revision.side_effect = ContractError("revision_not_found")
    assert client.get(run_path + f"/revisions/{uuid4()}", headers=auth).json() == {"detail": {"code": "not_found"}}


def test_review_requests_require_explicit_confirmation_and_bounded_typed_corrections(api, monkeypatch):
    client, _, row, _, _, auth = api
    work = Mock(side_effect=AssertionError("A rejected request must not execute the command."))
    monkeypatch.setattr(initiations, "execute_review", work)
    path = f"{PATH}/{row.id}"
    expected = {"expected_revision_id": str(uuid4())}
    headers = auth | {"Idempotency-Key": str(uuid4())}
    assert client.post(path + "/review", headers=auth, json=expected | {"confirm": True}).status_code == 400
    for confirmation in (False, 1, "true", None):
        response = client.post(path + "/review", headers=headers, json=expected | {"confirm": confirmation})
        assert response.status_code == 422
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {"detail": {"code": "invalid_request"}}
    invalid = (
        {"gates": {"planning_blocked": False}},
        {"manager_dates": {"commencement": None}},
        {"manager_dates": {"commencement": 0}},
        {"manager_dates": {"commencement": "2027-02-29"}},
        {"facts": [{"kind": "objectives", "value": "synthetic",
                    "quotation": {"page": 1, "text": "synthetic", "start": 0}}]},
    )
    for correction in invalid:
        response = client.post(path + "/revisions", headers=headers, json=expected | {"correction": correction})
        assert response.status_code == 422 and response.json() == {"detail": {"code": "invalid_request"}}
    assert client.post(path + "/revisions", headers=headers,
                       json=expected | {"correction": {"extra": "x" * 16384}}).status_code == 413
    for endpoint in ("/revisions", "/review"):
        assert client.options(path + endpoint, headers={
            "Origin": FRONTEND, "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,idempotency-key",
        }).is_success
    work.assert_not_called()


def test_cancelled_request_marks_running_worker_interrupted(api, monkeypatch):
    from anyio import from_thread

    _, manager, row, _, _, _ = api
    entered, proceed, completed = Event(), Event(), Event()
    observed = []

    def execution(*_args, reverify, **_kwargs):
        entered.set()
        try:
            assert proceed.wait(timeout=5)
            from_thread.run(reverify)
        except BaseException as error:
            observed.append(type(error))
        finally:
            completed.set()

    monkeypatch.setattr(initiations, "execute_contract", execution)

    async def run():
        runner = Lock()
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            settings=Settings(_env_file=None), contract_runner=runner,
        )))
        task = asyncio.create_task(initiations._advance(request, manager, row.id, operation="start", expected_attempt=0))
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        try:
            assert runner.locked()
            with pytest.raises(ContractError, match="execution_busy"):
                await initiations._advance(request, manager, row.id, operation="start", expected_attempt=0)
        finally:
            proceed.set()
        assert await asyncio.to_thread(completed.wait, 5)
        assert await asyncio.to_thread(runner.acquire, True, 5)
        runner.release()

    asyncio.run(run())
    assert observed == [ContractError]


def test_concurrent_request_polls_without_opening_another_runner(api, monkeypatch):
    client, _, row, _, _, auth = api
    entered, proceed = Event(), Event()

    def execute(*_args, **_kwargs):
        entered.set()
        assert proceed.wait(timeout=5)
        return SimpleNamespace(id=uuid4())

    run = Mock(side_effect=execute)
    monkeypatch.setattr(initiations, "execute_contract", run)
    path = f"{PATH}/{row.id}"
    body = {"expected_attempt": 0}
    with ThreadPoolExecutor(max_workers=1) as caller:
        owner = caller.submit(client.post, path + "/start", headers=auth, json=body)
        try:
            assert entered.wait(timeout=5)
            response = client.post(path + "/start", headers=auth, json=body)
            assert response.status_code == 409 and response.headers["location"] == path
            assert response.json() == {"detail": {"code": "execution_busy"}}
            assert client.get(response.headers["location"], headers=auth).status_code == 200
            run.assert_called_once()
        finally:
            proceed.set()
        assert owner.result(timeout=5).status_code == 200


@pytest.mark.parametrize("redirect", (False, True))
def test_production_model_uses_one_sdk_send_and_scoped_budget(monkeypatch, redirect):
    monkeypatch.setenv("GOOGLE_GENAI_HTTP_CLIENT", "httpx2")
    source = TrustedSourceV1(uuid4(), parse_pdf(synthetic_sows()[0]), ManagerInputsV1(client_name="Acme Logistics"))
    settings = Settings(_env_file=None, generation_provider="gemini", gemini_api_key="synthetic-key",
                        contract_analysis_timeout_seconds=87)
    sdk = []
    transport = []

    def send(request):
        transport.append((request, get_tracing_context()["enabled"]))
        if redirect:
            return SDKResponse(307, request=request, headers={"Location": "https://synthetic-redirect.invalid/"})
        return SDKResponse(200, request=request, json={"candidates": [{"finishReason": "STOP", "content": {"parts": [
            {"text": json.dumps(span_candidate(source, labelled_candidate(1)))},
        ]}}], "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 200,
                                "thoughtsTokenCount": 40, "totalTokenCount": 740}})

    def factory(*args, **kwargs):
        model = create_gemini_model(*args, **kwargs)
        client = model.client._api_client
        sdk.append(Mock(wraps=client.request))
        monkeypatch.setattr(client, "request", sdk[-1])
        monkeypatch.setattr(client._httpx_client, "_transport_for_url", lambda _: SDKTransport(send))
        return model

    monkeypatch.setattr(workflow, "create_gemini_model", factory)
    result = workflow.analyze_with_generation(source, settings)
    assert settings.gemini_model == "gemini-3.1-flash-lite"
    assert len(transport) == len(sdk) == 1
    request, tracing = transport[0]
    assert request.url.path.endswith("/models/gemini-3.8-flash:generateContent")
    assert tracing is False
    assert request.extensions["timeout"] == dict.fromkeys(("connect", "read", "write", "pool"), 87.0)
    assert request.headers["X-Server-Timeout"] == "87"
    wire = json.loads(request.content)["generationConfig"]
    assert wire["thinkingConfig"] == {"thinking_level": "LOW"} and wire["maxOutputTokens"] == 8192
    if redirect:
        assert result == AnalysisFailure(code="model_unavailable")
    else:
        assert isinstance(result, AnalysisSuccess)
    sdk[0].assert_called_once()
    assert sdk[0].call_args.args[3].timeout == 87_000
    assert sdk[0].call_args.args[3].retry_options.attempts == 1
