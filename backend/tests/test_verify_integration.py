import asyncio
import json
import socket
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timezone
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from anyio import to_thread
from starlette.datastructures import Headers

from app import contract_processing
from app.communication import Presentation, run_communication_agent
from app.db.contract_records import ContractError
from app.api.communication import QuestionRequest, ReplyRequest
from app.api.request_keys import idempotency_key
from app.contract_analysis.clarification import apply_reply, questions
from app.contract_analysis.schemas import ManagerInputsV1
from app.core.config import Settings
from app.db.contract_records import ExtractionSource, RevisionSnapshot
from app.db.authorization import ManagerContext
from app.integrations.document_storage import DocumentStorage, ObjectIdentity
from backend.scripts import verify_integration as verify
from backend.scripts import integration_knowledge
from backend.scripts.synthetic_knowledge import CORPUS, knowledge_pdf
from backend.tests.test_communication import atlas_missing_commencement
from backend.tests.test_grounded_planning import confirmed_atlas  # noqa: F401


def _args(phase, *flags):
    return verify._arguments(["--target", verify.m4.TARGET, "--ci-sha", "reviewed",
                              "--phase", phase, "--confirm-live", *flags])


PROVIDER = ("--provider-approved", "--confirm-free-tier")


def _history():
    return {"atlas_sha": "atlas", "initiation_id": str(uuid4()), "initiation_key": str(uuid4())}


def _receipt(failed, phase, **values):
    return failed | {"head": "reviewed", "source_fingerprints": [], "original_attempt_sha": "first",
                     "generation_model": verify.MODEL, "phase": phase, **values}


def _mock_history(monkeypatch):
    monkeypatch.setattr(verify, "_atlas_fingerprint", lambda *_: "atlas")
    monkeypatch.setattr(verify, "_first_attempt", lambda *_: "first")
    monkeypatch.setattr(verify, "_m6_permissions", lambda *_: None)
    db = Mock()
    monkeypatch.setattr(verify, "verify_bge_schema", lambda *_: None)
    db.execute.return_value.fetchall.return_value = [(verify.BGE_SCHEMA,)]
    db.execute.return_value.fetchone.return_value = None
    return db


@pytest.mark.parametrize(("phase", "flags"), [
    ("plan", []),
    ("retrieve", ["--provider-approved", "--confirm-free-tier"]),
    ("reindex-bge", []),
    ("retrieve", ["--approve-reindex"]),
    ("extract-retry", [*PROVIDER, "--embedding-interval-seconds", "15"]),
    ("plan", [*PROVIDER, "--embedding-interval-seconds", "15"]),
    ("clarify", []),
    ("inspect", ["--resume-clarification"]),
    ("inspect", ["--resume-planning"]),
    ("final", ["--provider-approved"]),
    ("approve-project", []),
    ("approve-email", []),
    ("send-email", ["--draft", str(uuid4())]),
    ("confirm-delivery", []),
])
def test_phase_rejects_missing_or_misplaced_approval(phase, flags):
    with pytest.raises(SystemExit):
        _args(phase, *flags)


def test_pending_and_wrong_exact_draft_stop_before_authentication(tmp_path, monkeypatch):
    db = _mock_history(monkeypatch)
    auth = Mock()
    monkeypatch.setattr(verify.m4, "_authenticated_window", auth)
    path = tmp_path / "state.json"
    failed = _history()
    receipt = _receipt(failed, "send-email_pending", draft_id=str(uuid4()))
    args = _args("send-email", "--draft", str(uuid4()), "--approve-brevo-send")
    path.write_text(json.dumps(receipt))
    with pytest.raises(verify.m4.ManagerError, match="already started"):
        asyncio.run(verify._run(args, None, db, {}, {}, failed, [], path))
    path.write_text(json.dumps(receipt | {"phase": "approve-email"}))
    with pytest.raises(verify.m4.ManagerError, match="exact email draft"):
        asyncio.run(verify._run(args, None, db, {}, {}, failed, [], path))
    auth.assert_not_called()


def test_missing_controlled_contact_does_not_start_phase(tmp_path, monkeypatch):
    @asynccontextmanager
    async def auth(*_):
        yield None, None, None, None

    db = _mock_history(monkeypatch)
    monkeypatch.setattr(verify.m4, "_authenticated_window", auth)
    monkeypatch.setattr(verify, "_check_scope", AsyncMock())
    request = AsyncMock(return_value=SimpleNamespace(content=json.dumps({
        "contract_revision_id": str(uuid4()), "project_id": str(uuid4()), "recipient": None,
        "drafting_available": False, "slots": [], "drafts": [], "deliveries": [], "delivery_events": [],
        "history_offset": 0, "has_more": False,
    })))
    monkeypatch.setattr(verify, "request", request)
    path = tmp_path / "state.json"
    failed = _history()
    receipt = _receipt(failed, "approve-project")
    path.write_text(json.dumps(receipt))
    args = _args("draft-email", *PROVIDER)
    settings = Settings(_env_file=None, brevo_test_recipient="controlled@example.com")
    with pytest.raises(verify.m4.ManagerError, match="verified contact"):
        asyncio.run(verify._run(args, settings, db, {}, {}, failed, [], path))
    assert json.loads(path.read_bytes()) == receipt
    request.assert_awaited_once()


def test_retry_never_starts_or_creates_a_second_initiation(monkeypatch):
    request = AsyncMock(side_effect=verify.m4.ManagerError("synthetic stop"))
    monkeypatch.setattr(verify, "request", request)
    route = f"/api/v1/initiations/{uuid4()}"
    with pytest.raises(verify.m4.ManagerError, match="synthetic stop"):
        asyncio.run(verify._retry_extract(None, route, {}, {}, None))
    request.assert_awaited_once_with(None, "POST", f"{route}/retry", json={"expected_attempt": 1})


@pytest.mark.parametrize(("column", "value"), [(0, "waiting"), (3, 2), (4, True), (5, "contract_review"),
                                                    (6, False), (7, 1), (8, 1)])
def test_ineligible_retry_states(column, value):
    db = Mock()
    valid = ["failed", "contract", "model_unavailable", 1, False, None, True, 0, 0]
    db.execute.return_value.fetchone.return_value = tuple(valid)
    atlas = {"initiation_id": str(uuid4()), "sha256": "synthetic"}
    failed = _history()
    assert verify._retry_state(db, atlas, failed)["retry_eligible"]
    valid[column] = value
    db.execute.return_value.fetchone.return_value = tuple(valid)
    assert not verify._retry_state(db, atlas, failed)["retry_eligible"]


def test_inspect_checks_the_exact_failed_scope_without_opening_a_journal(tmp_path, monkeypatch, capsys):
    db = _mock_history(monkeypatch)
    db.execute.return_value.fetchall.return_value = [(verify.M6,)]
    monkeypatch.setattr(verify.m4, "snapshot", lambda *_args, **_kw: {
        "revision": verify.M6, "counts": verify.FAILED_INVENTORY, "atlas_state": ["failed", "planning", None, None],
    })
    monkeypatch.setattr(verify, "_retry_state", lambda *_: {"retry_eligible": True, "attempts": 1})
    baseline = Mock()
    auth = Mock(side_effect=AssertionError("inspect must not sign in"))
    monkeypatch.setattr(verify, "_baseline", baseline)
    monkeypatch.setattr(verify.m4, "_authenticated_window", auth)
    path = tmp_path / "groq" / "state.json"
    asyncio.run(verify._run(_args("inspect"), None, db, {}, {}, _history() | {"provider_debits": {"extract": {}}}, [], path))
    assert '"retry_eligible": true' in capsys.readouterr().out
    baseline.assert_called_once()
    auth.assert_not_called()
    assert not path.parent.exists()


def test_operator_paces_new_groq_phase_before_authentication(tmp_path, monkeypatch):
    db = _mock_history(monkeypatch)
    events = []

    @asynccontextmanager
    async def auth(*_):
        events.append("auth")
        yield None, None, None, None

    async def sleep(seconds):
        events.append(seconds)

    monkeypatch.setattr(verify.m4, "_authenticated_window", auth)
    monkeypatch.setattr(verify.asyncio, "sleep", sleep)
    monkeypatch.setattr(verify.time, "time", lambda: 150)
    monkeypatch.setattr(verify, "_check_scope", AsyncMock())
    monkeypatch.setattr(verify, "_exercise", AsyncMock(return_value={}))
    monkeypatch.setattr(verify, "_require_exhausted_planning", Mock())
    monkeypatch.setattr(verify, "current_index", Mock(return_value=({}, {})))
    monkeypatch.setattr(verify, "knowledge_embedder", Mock())
    monkeypatch.setattr(verify.m4, "_evaluate_rankings", Mock(return_value=16))
    failed = _history()
    path = tmp_path / "state.json"
    active = path.with_name("stabilization.json")
    active.touch()
    receipt = _receipt(failed, "confirm-fresh", bge_versions={}, provider_finished_at={"groq": 100})
    monkeypatch.setattr(verify, "_stabilization_receipt", Mock(return_value=(active, {}, receipt)))
    active.with_name("bge-knowledge.json").write_text(json.dumps({
        "head": "reviewed", "schema": verify.BGE_SCHEMA, "source_fingerprints": [], "versions": {},
        "retrieval_rankings": {}, "retrieval_hits": 16,
    }))
    args = _args("plan", *PROVIDER, "--confirm-no-answer-review")
    asyncio.run(verify._run(args, None, db, {}, {}, failed, [], path))
    assert events == [11, "auth"]
    assert json.loads(active.read_bytes())["provider_finished_at"] == {"groq": 150}


def test_clarification_records_exact_client_reply_and_checks_resumption(confirmed_atlas, monkeypatch):
    before = atlas_missing_commencement(confirmed_atlas)
    original = RevisionSnapshot(uuid4(), 1, before.facts, before.evidence)
    route = f"/api/v1/initiations/{uuid4()}"
    revision_id, question_id, actor = uuid4(), uuid4(), uuid4()
    question = next(item for item in questions(before.facts) if "commencement" in item.resolutions)
    now = datetime.now(timezone.utc)
    saved = verify.SavedQuestion(id=question_id, contract_revision_id=original.id, answer_revision_id=None,
                                 supersedes_id=None, question=question, state="open", response=None,
                                 response_source=None, recorded_by=None, recorded_at=None, created_at=now)
    applied = None

    async def request(_http, method, path, status=200, **options):
        nonlocal applied
        assert status == 200
        if (method, path) == ("POST", f"{route}/review"):
            assert options["operation"] == "Confirm extracted contract"
            assert options["json"] == {"expected_revision_id": str(original.id), "confirm": True}
            return None
        if (method, path) == ("GET", f"{route}/clarifications"):
            result = verify.ClarificationStatus(contract_revision_id=original.id, can_record=True,
                                                questions=[question], history=[], stage="planning")
        elif (method, path) == ("POST", f"{route}/clarifications/questions"):
            body = QuestionRequest.model_validate(options["json"])
            assert (body.expected_revision_id, body.question_key) == (original.id, question.key)
            result = saved
        elif (method, path) == ("POST", f"{route}/clarifications/{question_id}/reply"):
            body = ReplyRequest.model_validate(options["json"])
            assert body.expected_revision_id == original.id and body.reply.source == "recorded_client_reply"
            applied = apply_reply(before, question, body.reply, question_id, actor, now)
            result = saved.model_copy(update={"answer_revision_id": revision_id, "state": "answered",
                                              "response_source": body.reply.source})
        else:
            assert (method, path) == ("GET", route)
            result = verify.InitiationDetail(
                id=uuid4(), client_id=verify.m4.CLIENT_ID, sow_version_id=uuid4(), requested_start=None,
                requested_deadline=None, workflow_status="ready", stage="planning", pending_action=None,
                advance_attempts=1, advance_id=None, advance_started_at=None, last_error_code=None,
                created_at=now, updated_at=now, current_revision_id=revision_id,
            )
        return SimpleNamespace(content=result.model_dump_json())

    async def read_revision(_http, path, identity):
        assert path == route and identity == revision_id and applied is not None
        return RevisionSnapshot(identity, 2, applied.facts, applied.evidence)

    monkeypatch.setattr(verify, "request", request)
    monkeypatch.setattr(verify.m4, "_revision", read_revision)
    assert asyncio.run(verify._clarify(None, route, original, confirmed_atlas)) == {
        "contract_id": str(revision_id), "clarification_id": str(question_id),
    }
    assert original.facts.manager_inputs.commencement is None


def test_clarification_config_can_download_signed_source_without_provider_credentials(monkeypatch):
    runtime = Settings(_env_file=None, supabase_url=f"https://{verify.m4.TARGET}.supabase.co")
    storage_key = "sb_secret_mock_storage"
    local = Settings(_env_file=None, supabase_secret_key=storage_key, groq_api_key="synthetic-groq",
                     gemini_api_key="synthetic-embeddings", brevo_api_key="synthetic-mail")
    monkeypatch.setattr(verify, "Settings", lambda **_: local)
    monkeypatch.setattr(verify.m4, "target_config", lambda _: {"CLIENTLAUNCH_SUPABASE_SECRET_KEY": storage_key})
    monkeypatch.setattr(verify.m4, "verified_runtime_settings", lambda _: runtime)
    pdf = b"synthetic PDF"
    source = ExtractionSource(ObjectIdentity(uuid4(), uuid4(), uuid4()), sha256(pdf).hexdigest(), len(pdf), 1,
                              ManagerInputsV1())
    download = AsyncMock(return_value=pdf)
    parsed = object()
    monkeypatch.setattr(DocumentStorage, "download", download)
    monkeypatch.setattr(contract_processing, "parse_pdf", lambda actual: parsed if actual == pdf else None)
    settings = verify._same_target_settings(_args("confirm-fresh", "--contract", str(uuid4())))
    assert (settings.groq_api_key, settings.gemini_api_key, settings.brevo_api_key) == (None, None, None)
    assert asyncio.run(to_thread.run_sync(contract_processing.parse_contract_source, runtime, source)) == "source_unavailable"
    download.assert_not_awaited()
    assert asyncio.run(to_thread.run_sync(contract_processing.parse_contract_source, settings, source)) is parsed
    download.assert_awaited_once_with(source.identity)


@pytest.mark.parametrize(("status", "headers", "message"), [
    (503, {"cache-control": "no-store"}, "Confirm extracted contract returned HTTP 503"),
    (200, {}, "Confirm extracted contract did not return Cache-Control"),
])
def test_review_diagnostic_distinguishes_status_from_cache_without_response_content(status, headers, message):
    http = SimpleNamespace(request=AsyncMock(return_value=httpx.Response(status, headers=headers, text="private body")))
    with pytest.raises(verify.m4.ManagerError, match=message) as error:
        asyncio.run(verify.request(http, "POST", "/review", operation="Confirm extracted contract"))
    assert "private body" not in str(error.value)


@pytest.mark.parametrize("unstarted", [True, False])
def test_clarification_recovery_preserves_parent_and_requires_no_persisted_writes(tmp_path, monkeypatch, unstarted):
    failed = _history()
    contract = str(uuid4())
    original = _receipt(failed, "clarify_pending", head=verify.CLARIFICATION_BASE, contract_id=contract,
                        extraction_evaluation=dict(matched=19, expected=19, missing=[], incorrect=[], unexpected_count=0),
                        provider_debits={"extract-retry": dict(groq_requests=1, groq_completion_ceiling=2560,
                                                               gemini_embedding_requests=0, gemini_embedding_texts=0)})
    path = tmp_path / "state.json"
    path.write_text(json.dumps(original))
    original_bytes = path.read_bytes()
    recovery = path.with_name("clarification-recovery.json")
    db = _mock_history(monkeypatch)
    db.execute.return_value.fetchone.return_value = (unstarted,)

    @asynccontextmanager
    async def auth(*_):
        yield None, None, None, None

    async def exercise(args, _http, _db, _atlas, _source, _retained, active_path, receipt, budget, _recipient):
        assert args.phase == "clarify" and budget is None and active_path == recovery
        assert original_bytes == path.read_bytes()
        assert receipt["phase"] == "clarify_pending" and receipt["contract_id"] == contract
        return {"contract_id": str(uuid4())}

    exercise = AsyncMock(side_effect=exercise)
    monkeypatch.setattr(verify.m4, "_authenticated_window", auth)
    monkeypatch.setattr(verify, "_check_scope", AsyncMock())
    monkeypatch.setattr(verify, "_exercise", exercise)
    args = _args("confirm-fresh", "--contract", contract)
    args.phase, args.resume_clarification = "clarify", True
    if unstarted:
        asyncio.run(verify._run(args, None, db, {}, {}, failed, [], path))
        new = json.loads(recovery.read_bytes())
        assert new["phase"] == "clarify" and new["provider_debits"] == original["provider_debits"]
        assert new["clarification_parent_sha256"] == sha256(original_bytes).hexdigest()
        with pytest.raises(verify.m4.ManagerError, match="recovery already started"):
            asyncio.run(verify._run(args, None, db, {}, {}, failed, [], path))
        exercise.assert_awaited_once()
    else:
        with pytest.raises(verify.m4.ManagerError, match="may have persisted"):
            asyncio.run(verify._run(args, None, db, {}, {}, failed, [], path))
        exercise.assert_not_awaited()
        assert not recovery.exists()
    assert path.read_bytes() == original_bytes


def test_planning_recovery_carries_first_failure_and_keeps_both_prior_journals(tmp_path):
    failed = _history()
    contract = str(uuid4())
    base = _receipt(failed, "clarify_pending", head=verify.CLARIFICATION_BASE)
    path = tmp_path / "state.json"
    path.write_text(json.dumps(base))
    initial_bytes = path.read_bytes()
    scope = {name: value for name, value in _receipt(failed, "draft").items() if name != "phase"}
    parent = scope | {"head": verify.PLANNING_BASE, "phase": "plan_pending", "contract_id": contract,
                      "clarification_parent_sha256": sha256(initial_bytes).hexdigest(), "retrieval_hits": 16,
                      "retrieval_rankings": {str(case): [] for case in range(1, 19)},
                      "provider_debits": {
                          "extract-retry": {"groq_requests": 1},
                          "retrieve": dict(groq_requests=0, groq_completion_ceiling=0,
                                           gemini_embedding_requests=8, gemini_embedding_texts=8),
                          "plan": dict(groq_requests=1, groq_completion_ceiling=768, gemini_embedding_requests=0,
                                       gemini_embedding_texts=0, last_groq_reservation=100.0),
                      }}
    clarified = path.with_name("clarification-recovery.json")
    clarified.write_text(json.dumps(parent))
    clarified_bytes = clarified.read_bytes()
    args = _args("plan", *PROVIDER, "--confirm-no-answer-review")
    args.contract, args.resume_planning = contract, True
    target, receipt = verify._continuation_receipt(args, path, scope)
    assert target == path.with_name("planning-recovery.json") and not target.exists()
    assert receipt["failed_planning_debit"] == parent["provider_debits"]["plan"]
    assert set(receipt["provider_debits"]) == {"extract-retry", "retrieve"}
    assert receipt["provider_finished_at"]["groq"] == 100.0
    assert receipt["planning_parent_sha256"] == sha256(clarified_bytes).hexdigest()
    assert path.read_bytes() == initial_bytes and clarified.read_bytes() == clarified_bytes
    target.write_text(json.dumps(receipt))
    with pytest.raises(verify.m4.ManagerError, match="already started"):
        verify._continuation_receipt(args, path, scope)
    assert verify._continuation_receipt(_args("inspect"), path, scope) == (target, receipt)


@pytest.mark.parametrize("same_claim", [True, False])
def test_planning_resume_requires_exact_closed_claim(same_claim):
    db = Mock()
    db.execute.return_value.fetchall.return_value = [
        ("planning_claimed", "success", "claim", None, None, None, None),
        ("planning_failed", "failed", "claim" if same_claim else "other", "planning_unavailable", "tool_selection",
         "request_rejected", "400"),
    ]
    receipt = _history() | {"contract_id": str(uuid4())}
    if same_claim:
        verify._require_failed_planning(db, receipt)
    else:
        with pytest.raises(verify.m4.ManagerError, match="claim and failure differ"):
            verify._require_failed_planning(db, receipt)


def test_draft_budget_retry_binds_prior_debit_without_overwriting_the_parent(tmp_path, monkeypatch):
    monkeypatch.setattr(verify.m4, "_git", Mock())
    journal = tmp_path / "stabilization.json"
    child = tmp_path / "planning-budget-recovery.json"
    original = _receipt(_history(), "plan_pending", head=verify.STABILIZATION_BASE, requested_start="2027-04-05",
                        extracted_contract_id=str(uuid4()), contract_id=str(uuid4()), baseline_audit_count=76,
                        bge_versions={}, exhausted_parent_sha256="reviewed-parent",
                        continuation_head=verify.DRAFT_BUDGET_BASE)
    failed = {"groq_requests": 1, "groq_completion_ceiling": 768, "last_groq_reservation": 160}
    extracted = {"groq_requests": 1, "groq_completion_ceiling": 2560, "last_groq_reservation": 100}
    original["provider_debits"] = {"fresh-extract": extracted, "plan": failed}
    journal.write_text(json.dumps(original))
    before = journal.read_bytes()
    args = _args("plan", *PROVIDER, "--confirm-no-answer-review", "--resume-draft-budget")
    recovery = verify._draft_budget_receipt(args, child, original, before)
    assert recovery["provider_debits"] == {"fresh-extract": extracted}
    assert recovery["failed_planning_debit"] == failed and recovery["provider_finished_at"] == {"groq": 160}
    assert recovery["contract_id"] == original["contract_id"] and journal.read_bytes() == before
    assert not child.exists()
    child.write_text(json.dumps(recovery))
    with pytest.raises(verify.m4.ManagerError, match="already started"):
        verify._draft_budget_receipt(args, child, original, before)
    args.resume_draft_budget = False
    assert verify._draft_budget_receipt(args, child, original, before) == recovery


def test_planning_recovery_submits_existing_revision_with_expected_attempt_one(monkeypatch):
    contract = uuid4()
    state = verify.PlanningStatus(contract_revision_id=contract, available=True, workflow_status="failed", stage="planning",
                                  attempts=1, advance_id=None, error_code="planning_unavailable", plan=None)
    request = AsyncMock(return_value=SimpleNamespace(content=state.model_dump_json()))
    revision = SimpleNamespace(id=contract)
    readback = AsyncMock(side_effect=verify.m4.ManagerError("stop after submission"))
    monkeypatch.setattr(verify, "request", request)
    monkeypatch.setattr(verify.m4, "_revision", AsyncMock(return_value=revision))
    monkeypatch.setattr(verify.m4, "_verify_plan", readback)
    args = _args("plan", *PROVIDER, "--confirm-no-answer-review")
    args.contract, args.resume_planning = str(contract), True
    receipt = _history() | {"contract_id": str(contract), "failed_planning_debit": {"groq_requests": 1}, "bge_versions": {}}
    with pytest.raises(verify.m4.ManagerError, match="stop after submission"):
        asyncio.run(verify._exercise(args, None, None, {}, {"versions": {}}, None, None, receipt, None, None))
    route = f"/api/v1/initiations/{receipt['initiation_id']}"
    request.assert_awaited_with(None, "POST", f"{route}/planning",
                                 json={"expected_revision_id": str(contract), "expected_attempt": 1})
    readback.assert_awaited_once_with(None, route, revision, set(), attempt=2)


def test_fresh_atlas_uses_normal_creation_and_start_with_exact_previous_source(monkeypatch):
    failed = _history()
    atlas = {"version_id": str(uuid4())}
    receipt = failed | {"requested_start": "2027-04-05"}
    identity = verify.UUID(receipt["initiation_id"])
    now = datetime.now(timezone.utc)
    status = verify.InitiationStatus(
        id=identity, client_id=verify.m4.CLIENT_ID, sow_version_id=verify.UUID(atlas["version_id"]),
        requested_start=verify.date(2027, 4, 5), requested_deadline=None, workflow_status="draft", stage="contract",
        pending_action=None, advance_attempts=0, advance_id=None, advance_started_at=None, last_error_code=None,
        created_at=now, updated_at=now,
    )
    stored = verify.InitiationDetail.model_validate(status.model_dump() | {"current_revision_id": uuid4()})
    request = AsyncMock(side_effect=[SimpleNamespace(content=status.model_dump_json()),
                                     SimpleNamespace(content=stored.model_dump_json())])
    finish = AsyncMock(return_value={"contract_id": str(stored.current_revision_id)})
    monkeypatch.setattr(verify, "request", request)
    monkeypatch.setattr(verify, "_verify_extraction", finish)
    route = f"/api/v1/initiations/{identity}"
    assert asyncio.run(verify._fresh_extract(None, route, atlas, receipt, None)) == {"contract_id": str(stored.current_revision_id)}
    assert request.await_args_list[0].args == (None, "POST", "/api/v1/initiations", 201)
    assert request.await_args_list[0].kwargs["json"] == {"client_id": str(verify.m4.CLIENT_ID),
                                                         "sow_version_id": atlas["version_id"], "requested_start": "2027-04-05"}
    request.assert_awaited_with(None, "POST", f"{route}/start", json={"expected_attempt": 0})
    finish.assert_awaited_once_with(None, route, atlas, receipt, None, stored, 1)


def test_reconcile_fresh_keeps_the_original_commit_and_bge_journal(tmp_path, monkeypatch):
    db = _mock_history(monkeypatch)
    failed = _history()
    path = tmp_path / "state.json"
    parent_path = path.with_name("planning-recovery.json")
    parent = {"phase": "plan_pending", "retrieval_hits": 16, "provider_debits": {"plan": {
        "groq_requests": 1, "groq_completion_ceiling": verify.PLANNING_TOOL_CAP,
        "gemini_embedding_requests": 1, "gemini_embedding_texts": 1, "last_groq_reservation": 100,
    }}}
    parent_path.write_text(json.dumps(parent))
    monkeypatch.setattr(verify, "_continuation_receipt", lambda *_: (parent_path, parent))
    monkeypatch.setattr(verify, "_require_exhausted_planning", Mock())
    ancestry = Mock()
    monkeypatch.setattr(verify.m4, "_git", ancestry)
    versions = {str(uuid4()): []}
    stabilization = path.with_name("stabilization.json")
    receipt = _receipt(failed, "fresh-extract_pending", head=verify.STABILIZATION_BASE,
                       exhausted_parent_sha256=sha256(parent_path.read_bytes()).hexdigest(), bge_versions=versions)
    stabilization.write_text(json.dumps(receipt))
    bge = path.with_name("bge-knowledge.json")
    bge.write_text(json.dumps({"head": verify.STABILIZATION_BASE, "schema": verify.BGE_SCHEMA, "source_fingerprints": [],
                               "versions": versions, "retrieval_hits": 16, "retrieval_rankings": {}}))
    original_bge = bge.read_bytes()
    monkeypatch.setattr(verify, "current_index", lambda *_: (versions, {}))
    monkeypatch.setattr(verify.m4, "_evaluate_rankings", lambda *_: 16)
    auth = Mock(side_effect=AssertionError("Reconciliation must use database reads only"))
    monkeypatch.setattr(verify.m4, "_authenticated_window", auth)
    contract = str(uuid4())
    reconcile = Mock(return_value={"phase": "confirm-fresh", "contract_id": contract, "continuation_head": "reviewed"})
    monkeypatch.setattr(verify, "_reconcile_fresh", reconcile)
    asyncio.run(verify._run(_args("reconcile-fresh", "--contract", contract), None, db, {}, {}, failed, [], path))
    ancestry.assert_called_once_with("merge-base", "--is-ancestor", verify.STABILIZATION_BASE, "reviewed")
    auth.assert_not_called()
    assert bge.read_bytes() == original_bge
    assert json.loads(stabilization.read_bytes()) == receipt | reconcile.return_value


def test_retrieval_is_local_and_needs_neither_provider_key(monkeypatch):
    local = Settings(_env_file=None)
    monkeypatch.setattr(verify, "Settings", lambda **_: local)
    monkeypatch.setattr(verify.m4, "target_config", lambda _: {})
    monkeypatch.setattr(verify.m4, "verified_runtime_settings", lambda _: local)
    settings = verify._same_target_settings(_args("retrieve"))
    assert settings.groq_api_key is settings.gemini_api_key is settings.brevo_api_key is None
    assert settings.bge_model_dir == local.bge_model_dir
    assert "retrieve" not in verify.ENVELOPES and "reindex-bge" not in verify.ENVELOPES


def test_bge_reindex_uses_exact_private_bytes_and_is_idempotent(monkeypatch):
    manager = ManagerContext(uuid4(), uuid4(), uuid4(), "Synthetic", "manager", "Synthetic")
    docs = {}
    sources = {}
    for key in CORPUS:
        old, document = str(uuid4()), str(uuid4())
        pdf = knowledge_pdf(key)
        sources[old] = [document, f"synthetic/{old}", sha256(pdf).hexdigest()]
        docs[document] = {"active_id": old, "items": [{"id": old}], "has_more": False, "pdf": pdf}
    calls = []

    async def request(_http, method, route, status=200, **kwargs):
        parts = route.split("/")
        doc = docs[parts[4]]
        calls.append((method, route))
        if method == "GET":
            return SimpleNamespace(json=lambda: doc)
        if route.endswith("/versions"):
            pdf = kwargs["files"]["file"][1]
            assert pdf == doc["pdf"] and status == (200, 201)
            nonce = idempotency_key(Headers(kwargs["headers"]))
            assert nonce is not None
            upload = integration_knowledge.upload_identity(manager, nonce,
                                                           verify.UUID(parts[4]), None, pdf, knowledge=True)
            version = {"id": str(upload.object.version_id), "version_no": 2, "status": "uploaded",
                       "updated_at": "synthetic", "recovery_available": False}
            doc["items"].append(version)
            return SimpleNamespace(json=lambda: {"version": version})
        assert route.endswith("/index") and kwargs["json"]["expected_active_id"] == doc["active_id"]
        assert kwargs["json"]["recover"] is False
        version = doc["items"][-1]
        assert parts[6] == version["id"]
        doc["active_id"] = version["id"]
        version.update(status="indexed", is_active=True, page_count=2)
        return SimpleNamespace(json=lambda: version)

    historical = Mock()
    monkeypatch.setattr(verify.m4, "_checked_corpus", historical)
    monkeypatch.setattr(verify.m4, "_request", request)
    monkeypatch.setattr(integration_knowledge, "current_index", lambda *_: ({}, {}))
    before = json.dumps(sources)
    asyncio.run(integration_knowledge.reindex(None, None, {}, {"versions": sources}, manager))
    assert [method for method, _ in calls].count("POST") == 16
    calls.clear()
    asyncio.run(integration_knowledge.reindex(None, None, {}, {"versions": sources}, manager))
    assert [method for method, _ in calls] == ["GET"] * 8
    assert historical.call_args.kwargs == {"historical": True, "check_audit": False}
    assert json.dumps(sources) == before


def test_fresh_extraction_stops_before_auth_when_bge_is_unqualified(tmp_path, monkeypatch):
    db = _mock_history(monkeypatch)
    parent = {"initiation_id": str(uuid4())}
    existing = _receipt(_history(), "plan_pending")
    path = tmp_path / "state.json"
    path.write_text(json.dumps(existing))
    monkeypatch.setattr(verify, "_stabilization_receipt", Mock(return_value=(path.with_name("stabilization.json"), parent, {})))
    monkeypatch.setattr(verify, "_require_exhausted_planning", Mock())
    auth = Mock()
    monkeypatch.setattr(verify.m4, "_authenticated_window", auth)
    with pytest.raises(verify.m4.ManagerError, match="Qualify the published BGE corpus"):
        asyncio.run(verify._run(_args("fresh-extract", *PROVIDER), None, db, {}, {}, existing, [], path))
    auth.assert_not_called()
    assert json.loads(path.read_bytes()) == existing


@pytest.mark.parametrize("revision", [verify.M6, verify.BGE_SCHEMA])
def test_preflight_reports_bge_schema_readiness(revision, monkeypatch, capsys):
    db = Mock()
    db.execute.return_value.fetchone.return_value = (1, True, True)
    settings = Settings(_env_file=None)
    status = Mock(return_value={"revision": revision})
    monkeypatch.setattr(verify.m4, "snapshot", status)
    monkeypatch.setattr(verify.m5, "_migration_grants", Mock())
    monkeypatch.setattr(verify, "_same_target_settings", Mock(return_value=settings))
    monkeypatch.setattr(verify, "knowledge_embedder", Mock())
    monkeypatch.setattr(verify, "_retry_state", Mock(return_value={"matching_source": True}))
    monkeypatch.setattr(verify.m4, "_checked_corpus", Mock())
    monkeypatch.setattr(verify.m4, "_ranked_sections", Mock(return_value=list(range(18))))
    monkeypatch.setattr(verify, "_controlled_contact_ready", Mock(return_value=False))
    monkeypatch.setattr(verify, "_mail_configuration_ready", Mock(return_value=False))
    parent = {"initiation_id": str(uuid4()), "retrieval_rankings": {}}
    verify._preflight(db, _args("preflight"), {}, {"versions": {}}, parent, settings, schema_revision=revision)
    status.assert_called_once_with(db, {}, successor=revision, in_read_only_transaction=True)
    assert json.loads(capsys.readouterr().out)["preflight"]["bge_schema_ready"] == (revision == verify.BGE_SCHEMA)


@pytest.mark.parametrize("revision", [verify.m4.REVISION, verify.M6, verify.BGE_SCHEMA])
def test_shared_snapshot_uses_exact_grants_for_hosted_revision(revision, monkeypatch):
    atlas = {field: str(uuid4()) for field in ("initiation_id", "version_id", "corrected_revision_id")}
    db = Mock()
    db.execute.return_value.fetchall.return_value = [(revision,)]

    def grants(_, table):
        if table == "document_versions":
            return []
        allowed = verify.m4.PLAN_GRANTS if table == "proposal_revisions" else verify.m4.CHUNK_GRANTS
        rows = [(op, col, "clientlaunch_runtime", False) for op, col in allowed]
        if table == "document_chunks" and has_bge_grant:
            rows.append(("INSERT", "embedding_bge", "clientlaunch_runtime", False))
        return rows

    def snapshot():
        return verify.m4.snapshot(db, atlas, successor=verify.BGE_SCHEMA if revision == verify.BGE_SCHEMA else verify.M6,
                                  in_read_only_transaction=True)

    catalog = [(17, "extensions", "0.8.2", True, True), (2,), (0,), (False, verify.m4.MAX_INPUT_BYTES, ["application/pdf"]),
               (2,), (True,), (10, 11, 11, 3, 4, 52, 8), (16, 0), (),
               ("ready", "planning", None, None, verify.UUID(atlas["corrected_revision_id"]), 2)]
    monkeypatch.setattr(verify.m4, "_grants", grants)
    db.execute.return_value.fetchone.side_effect = catalog
    has_bge_grant = revision == verify.BGE_SCHEMA
    assert snapshot()["revision"] == revision

    db.execute.return_value.fetchone.side_effect = catalog
    has_bge_grant = not has_bge_grant
    with pytest.raises(verify.m4.GrantMismatch) as error:
        snapshot()
    assert error.value.summary["table"] == "clientlaunch.document_chunks"


@pytest.mark.parametrize("extra", [
    ("INSERT", "embedding_bge", "clientlaunch_runtime", True),
    ("INSERT", "embedding_bge", "clientlaunch_runtime", False),
    ("SELECT", "internal_note\nsecret", "private-role@example.invalid", False),
    ("DELETE", "", "PUBLIC", False),
])
def test_inspect_reports_sanitized_acl_and_fails_closed(extra, monkeypatch, tmp_path, capsys):
    failed = _history()
    path = tmp_path / "state.json"
    db = _mock_history(monkeypatch)
    db.transaction.side_effect = lambda **_: nullcontext()
    monkeypatch.setattr(verify, "verify_bge_schema", integration_knowledge.verify_schema)
    monkeypatch.setattr(verify, "_sources", lambda _: ({}, {}, failed, [], path))
    monkeypatch.setattr(verify, "_same_target_settings", Mock())
    monkeypatch.setattr(verify.m4, "_git", lambda *_: "reviewed")
    monkeypatch.setattr(verify.m4, "operator_parameters", Mock())
    monkeypatch.setattr(verify.m4.bootstrap, "connect", lambda _: nullcontext(db))
    monkeypatch.setattr(verify.m4.bootstrap, "verify_session", Mock())
    authentication = Mock()
    monkeypatch.setattr(verify.m4, "_authenticated_window", authentication)
    grants = [(op, col, "clientlaunch_runtime", False) for op, col in verify.m4.BGE_CHUNK_GRANTS]
    monkeypatch.setattr(verify.m4, "_grants", lambda *_: [*grants, extra])

    assert verify.main(["--phase", "inspect", "--confirm-live", "--ci-sha", "reviewed", "--target", verify.m4.TARGET]) == 1
    output = capsys.readouterr().out
    report = json.loads(output.splitlines()[0])["permission_mismatch"]
    assert report["table"] == "clientlaunch.document_chunks"
    assert sorted(report["expected"]) == sorted(map(list, grants))
    assert len(report["actual"]) == len(grants) + 1
    if extra[2] == "private-role@example.invalid":
        assert "secret" not in output and extra[2] not in output
        assert report["actual"][-1] == ["SELECT", "<unreviewed column>", "<unreviewed role>", False]
    else:
        assert report["actual"][-1] == list(extra)
    authentication.assert_not_called()
    assert not path.exists()


def test_groq_communication_reserves_exact_cap_and_blocks_second_call(tmp_path, monkeypatch, confirmed_atlas):
    from app.integrations.generation import create_generation_model

    def blocked(*_args, **_kwargs):
        raise AssertionError("Network access is blocked")

    for attr in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, attr, blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    sent = []
    path = tmp_path / "state.json"

    def intercept(_transport, request):
        sent.append(json.loads(request.content)["max_completion_tokens"])
        reservation = json.loads(path.read_bytes())["provider_debits"]["draft-email"]
        assert reservation["groq_requests"] == 1 and reservation["groq_completion_ceiling"] == 512
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "role": "assistant", "content": Presentation().model_dump_json(),
        }}]})

    budget = verify.PhaseBudget(path, {}, "draft-email")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", intercept)
    with verify._provider_window(budget):
        settings = Settings(_env_file=None, groq_api_key="synthetic-integration-key", generation_provider="groq")
        model = create_generation_model(settings, None, 30, Mock(side_effect=blocked))
        contract = RevisionSnapshot(uuid4(), 1, confirmed_atlas.facts, confirmed_atlas.evidence)
        assert run_communication_agent(model, "kickoff", None, contract, check_active=lambda: None)[
            "selection"
        ] == Presentation()
        with pytest.raises(ContractError, match="communication_unavailable"):
            run_communication_agent(model, "kickoff", None, contract, check_active=lambda: None)
    assert sent == [512]
