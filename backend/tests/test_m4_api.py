"""Exercise the authenticated M4 API contracts with local provider doubles."""

from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime
from hashlib import sha256
from typing import Annotated
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient

from app import planning_processing
from app.api import authentication, initiations, knowledge
from app.api.authorization import require_manager_context
from app.core.config import Settings
from app.db.authorization import ManagerContext
from app.db.contract_records import ContractError
from app.db.knowledge_records import IndexClaim, KnowledgeVersion
from app.db.planning_records import PlanningStatus
from app.integrations.document_storage import ObjectIdentity
from app.integrations.supabase_auth import AuthenticatedIdentity, InvalidAccessToken
from app.main import create_app
from app.planning import PlanningProviderError
from backend.scripts.synthetic_knowledge import knowledge_pdf

FRONTEND = "http://127.0.0.1:5173"
HEADERS = {"Authorization": "Bearer synthetic", "Origin": FRONTEND}


@pytest.fixture
def manager_api(monkeypatch):
    manager = ManagerContext(uuid4(), uuid4(), uuid4(), "Synthetic Manager", "manager", "Synthetic Org")

    async def verify(_settings, token):
        if token != "synthetic":
            raise InvalidAccessToken()
        return AuthenticatedIdentity(manager.auth_user_id)

    monkeypatch.setattr(authentication, "verify_access_token", AsyncMock(side_effect=verify))
    app = create_app(Settings(_env_file=None))

    def context(_identity: Annotated[AuthenticatedIdentity, Depends(authentication.require_authenticated_identity)]):
        return manager

    app.dependency_overrides[require_manager_context] = context
    with TestClient(app) as client:
        yield client, manager


def test_knowledge_search_is_private_bounded_and_skips_provider_without_corpus(manager_api, monkeypatch):
    client, _ = manager_api
    records = Mock()
    records.has_index.return_value = False
    monkeypatch.setattr(knowledge, "_records", Mock(return_value=records))
    factory = Mock()
    monkeypatch.setattr(knowledge, "knowledge_embedder", factory)
    route = "/api/v1/knowledge/search"
    assert client.post(route, json={"query": "synthetic"}).status_code == 401
    assert client.post(route, headers=HEADERS, json={"query": "synthetic", "organization_id": str(uuid4())}).status_code == 422
    assert client.post(route, headers=HEADERS, json={"query": "synthetic", "top_k": 7}).status_code == 422
    assert client.post(route, headers=HEADERS, json={"query": "a" * 6000}).status_code == 413
    response = client.post(route, headers=HEADERS, json={"query": "synthetic"})
    assert response.status_code == 200 and response.json() == []
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["access-control-allow-origin"] == FRONTEND
    factory.assert_not_called()
    records.search.assert_not_called()


@pytest.mark.parametrize("revoked", [False, True])
def test_index_route_revalidates_after_parsing_before_embedding(manager_api, monkeypatch, revoked):
    client, manager = manager_api
    pdf = knowledge_pdf("qa-testing-handbook")
    document, version, token = uuid4(), uuid4(), uuid4()
    object_id = ObjectIdentity(manager.organization_id, document, version)
    clock = datetime.now(UTC)
    records = Mock()
    records.claim_index.return_value = IndexClaim(object_id, token, None, "Synthetic QA", len(pdf), sha256(pdf).hexdigest())
    records.finish_index.return_value = KnowledgeVersion(
        id=version, version_no=1, byte_size=len(pdf), page_count=2, status="indexed",
        error_code=None, created_at=clock, updated_at=clock, is_active=True,
    )
    monkeypatch.setattr(knowledge, "_records", Mock(return_value=records))
    store = Mock(download=AsyncMock(return_value=pdf))

    @asynccontextmanager
    async def storage(_settings):
        yield store

    monkeypatch.setattr(knowledge, "open_document_storage", storage)
    if revoked:
        parse = knowledge.parse_pdf

        async def reject(_settings, _token):
            raise InvalidAccessToken()

        def parse_then_revoke(data):
            parsed = parse(data)
            monkeypatch.setattr(authentication, "verify_access_token", reject)
            return parsed

        monkeypatch.setattr(knowledge, "parse_pdf", parse_then_revoke)
    embedder = Mock()
    embedder.embed_passages.side_effect = lambda passages: [[1.0] + [0.0] * 383 for _ in passages]
    monkeypatch.setattr(knowledge, "knowledge_embedder", Mock(return_value=embedder))
    path = f"/api/v1/knowledge/{document}/versions/{version}/index"
    response = client.post(path, headers=HEADERS, json={
        "observed_at": clock.isoformat(), "expected_active_id": None, "recover": False,
    })
    if revoked:
        assert response.status_code == 401
        embedder.embed_passages.assert_not_called()
        records.finish_index.assert_not_called()
        return
    assert response.status_code == 200 and response.json()["is_active"]
    assert "processing_token" not in response.json() and "sha256" not in response.json()
    store.download.assert_awaited_once_with(object_id)
    claim, pages, persisted, error = records.finish_index.call_args.args
    assert claim.token == token and pages == 2 and error is None
    assert [chunk.page for chunk, _ in persisted] == [1, 2]
    assert len(persisted[0][1]) == 384


def test_stale_or_foreign_planning_request_never_executes_provider(manager_api, monkeypatch):
    client, _ = manager_api
    row, current = uuid4(), uuid4()
    status = Mock(return_value=PlanningStatus(
        contract_revision_id=current, available=True, workflow_status="ready", stage="planning", attempts=0,
        advance_id=None, error_code=None, plan=None,
    ))
    monkeypatch.setattr(initiations, "_database", Mock())
    monkeypatch.setattr(initiations, "planning_status", status)
    execute = Mock(side_effect=AssertionError("Provider execution must not occur"))
    monkeypatch.setattr(initiations, "execute_planning", execute)
    path = f"/api/v1/initiations/{row}/planning"
    body = {"expected_revision_id": str(uuid4()), "expected_attempt": 0}
    assert client.post(path, headers=HEADERS, json=body).json() == {"detail": {"code": "revision_changed"}}
    body["expected_revision_id"] = str(current)
    response = client.post(path, headers=HEADERS, json=body)
    assert response.status_code == 503 and response.json() == {"detail": {"code": "planning_unavailable"}}
    status.side_effect = ContractError("initiation_not_found")
    assert client.post(path, headers=HEADERS, json=body).json() == {"detail": {"code": "not_found"}}
    execute.assert_not_called()


@pytest.mark.parametrize("revoked", [False, True])
def test_provider_failure_rechecks_authorization_before_saving_diagnostics(monkeypatch, revoked):
    provider_failure = PlanningProviderError("draft", TimeoutError("synthetic private content"))
    engine, advance = Mock(), Mock()
    monkeypatch.setattr(planning_processing, "create_execution_engine", Mock(return_value=engine))
    monkeypatch.setattr(planning_processing, "planning_advance", Mock(return_value=nullcontext(advance)))
    records = Mock()
    records.has_index.return_value = True
    monkeypatch.setattr(planning_processing, "KnowledgeRecords", Mock(return_value=records))
    monkeypatch.setattr(planning_processing, "create_gemini_model", Mock())
    monkeypatch.setattr(planning_processing, "knowledge_embedder", Mock())
    monkeypatch.setattr(planning_processing, "generate_plan", Mock(side_effect=provider_failure))
    reverify = AsyncMock()
    run = Mock(side_effect=[None, ContractError("execution_interrupted") if revoked else None])
    monkeypatch.setattr(planning_processing.from_thread, "run", run)
    settings = Settings(_env_file=None, generation_provider="gemini", planning_model="gemini-3.8-flash")
    args = settings, Mock(), Mock(), uuid4(), uuid4(), 0, None, reverify

    if revoked:
        with pytest.raises(ContractError, match="execution_interrupted"):
            planning_processing.execute_planning(*args)
        advance.fail.assert_not_called()
        advance.check_active.assert_not_called()
    else:
        planning_processing.execute_planning(*args)
        advance.check_active.assert_called_once()
        advance.fail.assert_called_once_with("planning_unavailable", provider_failure=provider_failure.failure)
    assert run.call_count == 2
    advance.publish.assert_not_called()
    engine.dispose.assert_called_once()


@pytest.mark.parametrize("ready", [False, True])
def test_planning_rejects_missing_index_or_model_before_claim(monkeypatch, ready):
    from app.db.document_records import DocumentError

    engine, advance = Mock(), Mock()
    index = Mock()
    index.has_index.return_value = ready
    monkeypatch.setattr(planning_processing, "create_execution_engine", Mock(return_value=engine))
    monkeypatch.setattr(planning_processing, "planning_advance", advance)
    monkeypatch.setattr(planning_processing, "KnowledgeRecords", Mock(return_value=index))
    monkeypatch.setattr(planning_processing, "knowledge_embedder", Mock(side_effect=DocumentError(503, "embedding_unavailable")))
    monkeypatch.setattr(planning_processing.from_thread, "run", Mock())
    expected = "planning_retrieval_unavailable" if ready else "planning_insufficient_knowledge"
    with pytest.raises(ContractError, match=expected):
        planning_processing.execute_planning(Settings(_env_file=None), Mock(), Mock(), uuid4(), uuid4(), 0, None, AsyncMock())
    advance.assert_not_called()
    engine.dispose.assert_called_once()
