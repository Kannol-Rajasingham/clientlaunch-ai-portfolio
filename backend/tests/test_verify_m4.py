"""Offline guard and wire-budget regressions for the operator command."""

import asyncio
import json
from contextlib import asynccontextmanager, contextmanager, nullcontext
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

from backend.scripts import verify_m4
from backend.scripts.provision_manager import ManagerError


@pytest.mark.parametrize(("response", "expected"), [
    (httpx.Response(400, json={"detail": {"code": "upload_key_required", "message": "private-payload"}}),
     "HTTP 400 (upload_key_required)"),
    (httpx.Response(409, json={"detail": {"code": "revision_changed"}}), "HTTP 409 (revision_changed)"),
    (httpx.Response(400, json={"detail": {"code": "private_payload"}}), "HTTP 400,"),
    (httpx.Response(400, content=b"private-payload"), "HTTP 400,"),
    (httpx.Response(400, json={"detail": {"code": "upload_key_required", "data": "x" * 4096}}), "HTTP 400,"),
])
def test_request_reports_only_reviewed_api_error_code(response, expected):
    http = Mock(request=AsyncMock(return_value=response))
    with pytest.raises(ManagerError) as error:
        asyncio.run(verify_m4._request(http, "POST", "/synthetic/private-path", (200, 201)))
    assert expected in str(error.value)
    assert "private" not in str(error.value)


@pytest.mark.parametrize("phase,flags", [
    ("preflight", []),
    ("preflight", ["--confirm-live", "--confirm-pinned-ci"]),
    ("apply", ["--confirm-live"]),
    ("inspect", ["--confirm-live", "--apply-approved"]),
    ("exercise", ["--confirm-live", "--confirm-free-tier", "--provider-interval-seconds", "0"]),
    ("resume", ["--confirm-live", "--confirm-pinned-ci", "--resume-from", verify_m4.LEGACY_HEAD,
                "--confirm-free-tier", "--provider-interval-seconds", "16"]),
    ("resume", ["--confirm-live", "--confirm-legacy-retrieval-gap", "--resume-from", verify_m4.LEGACY_HEAD,
                "--confirm-free-tier", "--provider-interval-seconds", "16"]),
    ("exercise", ["--confirm-live", "--confirm-legacy-retrieval-gap", "--resume-from", verify_m4.LEGACY_HEAD,
                  "--confirm-free-tier", "--provider-interval-seconds", "16"]),
])
def test_incomplete_hosted_guards_exit_before_trusting_checkout(monkeypatch, phase, flags):
    monkeypatch.setattr(verify_m4, "_checkout", lambda: pytest.fail("Host guard should have stopped the command"))
    with pytest.raises(SystemExit, match="2"):
        verify_m4.main(["--target", verify_m4.TARGET, "--phase", phase, *flags])


@pytest.fixture
def receipt_window(monkeypatch, tmp_path):
    target = verify_m4.TARGET
    cache = tmp_path / ".cache"
    path = cache / "m4-hosted-verification" / target / "state.json"
    prior = cache / "m3-atlas-verification" / target / "state.json"
    path.parent.mkdir(parents=True)
    prior.parent.mkdir(parents=True)
    prior.write_text(json.dumps({
        "target": target,
        "recovery_state": ["failed", "contract", "extraction_attempts_exhausted"],
    }), encoding="utf-8")
    observed = {"counts": verify_m4.CLEAN_COUNTS, "atlas_state": ["ready", "planning", None, None]}
    receipt = {"head": "reviewed", "target": target, "phase": "verified", "baseline": {"revision": verify_m4.PARENT}}
    path.write_text(json.dumps(receipt), encoding="utf-8")

    url = SimpleNamespace(username="migrator", host="example.invalid", password="test", query={"sslrootcert": "test"})
    local = SimpleNamespace(planning_model=verify_m4.MODEL, gemini_api_key=None,
                            gemini_embedding_model=verify_m4.EMBEDDING_MODEL,
                            gemini_embedding_dimensions=verify_m4.EMBEDDING_DIMENSIONS)
    operator = Mock()
    operator.execute.return_value.fetchone.return_value = (True,)
    db = Mock(transaction=lambda **_: nullcontext())
    db.execute.return_value.fetchone.return_value = (1.0,)
    bootstrap = verify_m4.bootstrap
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(verify_m4, "REPO", tmp_path)
    monkeypatch.setattr(verify_m4, "_checkout", lambda: receipt["head"])
    monkeypatch.setattr(bootstrap, "private_env", lambda: {})
    monkeypatch.setattr(bootstrap, "custom_connections", lambda *_: {
        bootstrap.MIGRATOR: {"user": url.username, "host": url.host, "password": url.password, "sslrootcert": "test"},
        bootstrap.RUNTIME: {},
    })
    monkeypatch.setattr(bootstrap, "connect", lambda params: nullcontext(operator if params is operator else db))
    monkeypatch.setattr(bootstrap, "verify_session", Mock())
    monkeypatch.setattr(verify_m4, "operator_parameters", lambda *_: operator)
    monkeypatch.setattr(verify_m4, "target_config", lambda _: {"CLIENTLAUNCH_GEMINI_API_KEY": "test"})
    monkeypatch.setattr(verify_m4, "verified_runtime_settings", lambda _: Mock())
    monkeypatch.setattr(verify_m4, "Settings", lambda **_: local)
    monkeypatch.setattr(verify_m4, "business_database_url", lambda *_, **__: url)
    monkeypatch.setattr(verify_m4, "require_gemini_api_key", lambda _: Mock(get_secret_value=lambda: "test"))
    monkeypatch.setattr(verify_m4, "_verified_migration", Mock())
    snapshot = Mock(return_value=observed)
    monkeypatch.setattr(verify_m4, "snapshot", snapshot)
    monkeypatch.setattr(verify_m4, "supabase_api_key", Mock(side_effect=AssertionError("Unexpected exercise")))

    def run(phase):
        flags = ["--confirm-free-tier", "--provider-interval-seconds", "16"] if phase == "exercise" else []
        return verify_m4.main(["--target", target, "--phase", phase, "--confirm-live", *flags])

    return SimpleNamespace(path=path, receipt=receipt, operator=operator, observed=observed, snapshot=snapshot, run=run)


def test_verified_postflight_rechecks_migration_without_rewriting_receipt(receipt_window):
    before = receipt_window.path.read_bytes()
    assert receipt_window.run("postflight") == 0
    verify_m4._verified_migration.assert_called_once_with(receipt_window.observed, receipt_window.receipt["baseline"])
    assert receipt_window.path.read_bytes() == before


def test_postflight_records_verified_without_replacing_baseline(receipt_window):
    applied = dict(receipt_window.receipt, phase="applied")
    receipt_window.path.write_text(json.dumps(applied), encoding="utf-8")
    assert receipt_window.run("postflight") == 0
    assert json.loads(receipt_window.path.read_text(encoding="utf-8")) == receipt_window.receipt


@pytest.mark.parametrize("phase", ["postflight", "exercise"])
def test_receipt_advance_while_waiting_for_lock_blocks_stale_phase(receipt_window, capsys, phase):
    advanced = dict(receipt_window.receipt, phase="exercising", step="retrieval 8", embedding_requests=16)

    def lock(query):
        assert "pg_try_advisory_lock" in query
        receipt_window.path.write_text(json.dumps(advanced), encoding="utf-8")
        return Mock(fetchone=lambda: (True,))

    receipt_window.operator.execute.side_effect = lock
    assert receipt_window.run(phase) == 1
    assert "receipt changed while acquiring" in capsys.readouterr().out
    assert json.loads(receipt_window.path.read_text(encoding="utf-8")) == advanced
    receipt_window.snapshot.assert_not_called()


@pytest.mark.parametrize("phase", ["postflight", "exercise"])
def test_started_exercise_cannot_be_replayed_even_with_clean_inventory(receipt_window, capsys, phase):
    started = dict(receipt_window.receipt, phase="exercising", step="retrieval 8", embedding_requests=16)
    receipt_window.path.write_text(json.dumps(started), encoding="utf-8")
    before = receipt_window.path.read_bytes()
    assert receipt_window.run(phase) == 1
    assert "An M4 exercise already started" in capsys.readouterr().out
    verify_m4.supabase_api_key.assert_not_called()
    assert receipt_window.path.read_bytes() == before


def test_exercise_rejects_changed_hosted_inventory_with_verified_receipt(receipt_window, capsys):
    receipt_window.observed["counts"] = [10, 11, 11, 2, 2, 35, 8, 16, 0]
    before = receipt_window.path.read_bytes()
    assert receipt_window.run("exercise") == 1
    assert "untouched corpus" in capsys.readouterr().out
    verify_m4.supabase_api_key.assert_not_called()
    assert receipt_window.path.read_bytes() == before


def test_failed_sign_in_leaves_postflight_evidence_retryable(monkeypatch, tmp_path):
    path = tmp_path / "state.json"
    receipt = {"phase": "verified", "baseline": {"revision": verify_m4.PARENT}}
    verify_m4._stamp(path, receipt)
    before = path.read_bytes()
    subject = uuid4()
    operator = Mock()
    operator.execute.return_value.fetchall.return_value = [(subject, uuid4(), uuid4(), "Manager", "Organization")]
    monkeypatch.setattr("app.main.create_app", Mock())
    monkeypatch.setattr(verify_m4, "prompt_login", lambda: ("manager@example.invalid", "test"))
    sign_in = AsyncMock(side_effect=ManagerError("Password authentication failed."))
    monkeypatch.setattr(verify_m4, "sign_in", sign_in)
    settings = Mock()

    with pytest.raises(ManagerError, match="Password authentication failed"):
        asyncio.run(verify_m4.exercise(settings, operator, {"initiation_id": str(uuid4())}, path, receipt, 16))
    sign_in.assert_awaited_once_with(settings, subject, "manager@example.invalid", "test")
    assert path.read_bytes() == before


@pytest.mark.parametrize("error_code,reported", [("planning_unavailable", "planning_unavailable"), ("arbitrary", "unclassified")])
def test_planning_reports_fenced_failure_from_http_200_without_replaying(monkeypatch, tmp_path, error_code, reported):
    path = tmp_path / "state.json"
    revision_id = uuid4()
    receipt = {"phase": "exercising", "retrieval_rankings": {"9": ["recorded"]}, "embedding_requests": 26}
    ready = {"contract_revision_id": str(revision_id), "available": True, "workflow_status": "ready", "stage": "planning",
             "attempts": 0, "advance_id": None, "error_code": None, "plan": None}
    failed = dict(ready, workflow_status="failed", attempts=1, error_code=error_code)
    http = Mock(request=AsyncMock(side_effect=[
        httpx.Response(200, headers={"cache-control": "no-store"}, json=ready),
        httpx.Response(200, headers={"cache-control": "no-store"}, json=failed),
    ]))
    readback = AsyncMock()
    monkeypatch.setattr(verify_m4, "_verify_plan", readback)
    budget = verify_m4.ProviderBudget(0, embeddings=26, embedding_texts=34)

    with pytest.raises(ManagerError, match=rf"attempt 1 failed \({reported}\)"):
        asyncio.run(verify_m4._execute_plan(http, "/atlas", SimpleNamespace(id=revision_id), path, receipt, budget))

    assert [call.args[0] for call in http.request.await_args_list] == ["GET", "POST"]
    readback.assert_not_awaited()
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "phase": "exercising", "retrieval_rankings": {"9": ["recorded"]},
        "embedding_requests": 26, "step": verify_m4.PLANNING_STEP,
    }


def test_actual_sdk_http_budget_limits_models_dimensions_and_attempts():
    written = []
    budget = verify_m4.ProviderBudget(0, lambda **counts: written.append(counts))
    base = "https://generativelanguage.googleapis.com/v1beta/models"
    model = f"{base}/{verify_m4.MODEL}:generateContent"
    embedding = f"{base}/{verify_m4.EMBEDDING_MODEL}:batchEmbedContents"
    for ceiling in (800, 4200, 4200, 4200):
        budget.reserve(httpx.Request("POST", model, json={"generationConfig": {"maxOutputTokens": ceiling}}))
    for _ in range(30):
        budget.reserve(httpx.Request("POST", embedding, json={"requests": [{"outputDimensionality": 768}]}))
    with pytest.raises(ManagerError, match="budget"):
        budget.reserve(httpx.Request("POST", embedding, json={"requests": [{"outputDimensionality": 768}]}))
    with pytest.raises(ManagerError, match="budget"):
        budget.reserve(httpx.Request("POST", model, json={"generationConfig": {"maxOutputTokens": 4200}}))
    assert written[-1] == {"embedding_requests": 30, "embedding_texts": 30, "planning_requests": 4, "output_ceiling": 13_400}
    with pytest.raises(ManagerError, match="dimension"):
        verify_m4.ProviderBudget(0).reserve(httpx.Request("POST", embedding, json={"outputDimensionality": 1024}))
    with pytest.raises(ManagerError, match="destination"):
        verify_m4.ProviderBudget(0).reserve(httpx.Request("POST", "https://example.invalid/generateContent", json={}))


def _legacy_receipt(**changes):
    return {"head": verify_m4.LEGACY_HEAD, "target": verify_m4.TARGET, "phase": "exercising",
            "step": "retrieval 8", "embedding_requests": 16, "planning_requests": 0, "output_ceiling": 0,
            "baseline": {"revision": verify_m4.PARENT}, "versions": {}, **changes}


def _embedding(texts=1):
    return httpx.Request("POST", f"https://generativelanguage.googleapis.com/v1beta/models/"
                         f"{verify_m4.EMBEDDING_MODEL}:batchEmbedContents",
                         json={"requests": [{"outputDimensionality": 768}] * texts})


def test_resumed_budget_carries_forward_all_reservations():
    assert verify_m4._resume_state(_legacy_receipt(), "reviewed") == (16, 24)
    budget = verify_m4.ProviderBudget(0, embeddings=16, embedding_texts=24)
    with pytest.raises(ManagerError, match="budget"):
        budget.reserve(_embedding(2))
    for _ in range(14):
        budget.reserve(_embedding())
    assert (budget.embeddings, budget.embedding_texts) == (30, 38)
    with pytest.raises(ManagerError, match="budget"):
        budget.reserve(_embedding())


def test_receipt_checkpoint_retries_transient_windows_replacement(monkeypatch, tmp_path):
    lock_error = PermissionError("sharing violation")
    lock_error.winerror = 32
    write = Mock(side_effect=[lock_error, None])
    sleep = Mock()
    monkeypatch.setattr(verify_m4, "_stamp_receipt", write)
    monkeypatch.setattr(verify_m4.time, "sleep", sleep)
    path, receipt = tmp_path / "state.json", _legacy_receipt()
    verify_m4._stamp(path, receipt, embedding_requests=17)
    assert write.call_count == 2
    write.assert_called_with(path, receipt, embedding_requests=17)
    sleep.assert_called_once_with(0.05)


def test_resume_refuses_ambiguous_new_search_or_planning():
    receipt = _legacy_receipt(resume_head="reviewed", legacy_retrieval_gap=list(range(1, 9)),
                              legacy_pending_step="retrieval 8",
                              step="retrieval 10", retrieval_rankings={"9": ["1", "2", "3", "4"]},
                              embedding_requests=17, embedding_texts=25)
    assert verify_m4._resume_state(receipt, "reviewed") == (17, 25)
    with pytest.raises(ManagerError, match="already reserved"):
        verify_m4._resume_state(receipt | {"embedding_requests": 18, "embedding_texts": 26}, "reviewed")
    with pytest.raises(ManagerError, match="before any Atlas planning request"):
        verify_m4._resume_state(receipt | {"step": verify_m4.PLANNING_STEP}, "reviewed")


def test_resume_requires_reviewed_descendant_and_scoped_diff(monkeypatch):
    git = Mock(side_effect=["", "backend/scripts/verify_m4.py\ndocs/m4-hosted-verification.md"])
    monkeypatch.setattr(verify_m4, "_git", git)
    receipt = _legacy_receipt()
    verify_m4._reviewed_receipt(receipt, "reviewed", verify_m4.TARGET, "resume", verify_m4.LEGACY_HEAD)
    git.assert_any_call("merge-base", "--is-ancestor", verify_m4.LEGACY_HEAD, "reviewed")
    assert receipt["head"] == verify_m4.LEGACY_HEAD
    verify_m4._reviewed_receipt(receipt | {"resume_head": "reviewed"}, "reviewed", verify_m4.TARGET, "inspect", None)
    git.side_effect = ["", "backend/scripts/verify_m4.py\nbackend/app/planning.py"]
    with pytest.raises(ManagerError, match="outside the M4 resume files"):
        verify_m4._reviewed_receipt(receipt, "reviewed", verify_m4.TARGET, "resume", verify_m4.LEGACY_HEAD)
    with pytest.raises(ManagerError, match="reviewed successor"):
        verify_m4._reviewed_receipt(receipt | {"resume_head": "other"}, "reviewed", verify_m4.TARGET,
                                    "resume", verify_m4.LEGACY_HEAD)


def test_resumed_corpus_checks_exact_indexed_text_and_receipt():
    versions, rows = {}, []
    for key, (title, _) in verify_m4.CORPUS.items():
        pdf = verify_m4.knowledge_pdf(key)
        chunks = verify_m4.chunk_pdf(verify_m4.parse_pdf(pdf))
        version, document, digest = str(uuid4()), str(uuid4()), sha256(pdf).hexdigest()
        object_key = f"organization/{document}/{version}.pdf"
        versions[version] = [document, object_key, digest]
        for ordinal, chunk in enumerate(chunks, 1):
            rows.append((version, document, object_key, digest, title, 1, 2, len(pdf), str(uuid4()),
                         ordinal, chunk.page, chunk.page, chunk.section, chunk.text))
    operator = Mock()
    atlas = {"initiation_id": str(uuid4())}
    operator.execute.side_effect = [Mock(fetchall=lambda: rows), Mock(fetchall=lambda: list(verify_m4.INDEX_AUDIT.items()))]
    assert len(verify_m4._checked_corpus(operator, atlas, versions)) == 16
    rows[-1] = (*rows[-1][:-1], "different text")
    operator.execute.side_effect = [Mock(fetchall=lambda: rows)]
    with pytest.raises(ManagerError, match="indexed passage differs"):
        verify_m4._checked_corpus(operator, atlas, versions)


@pytest.mark.parametrize("saved_cases,misses,plans", [(0, 1, True), (2, 2, False)])
def test_resume_only_runs_remaining_searches_and_gates_one_plan(monkeypatch, tmp_path, saved_cases, misses, plans):
    path = tmp_path / "state.json"
    receipt = _legacy_receipt()
    revision = SimpleNamespace(id=uuid4())
    passages = {str(index): {"chunk_id": str(index), "section": section}
                for index, (_, section) in enumerate(verify_m4.RETRIEVAL_CASES[:16], 1)}
    if saved_cases:
        receipt.update(resume_head="reviewed", legacy_retrieval_gap=list(range(1, 9)), step=None,
                       legacy_pending_step="retrieval 8",
                       embedding_requests=16 + saved_cases, embedding_texts=24 + saved_cases,
                       retrieval_rankings={str(case): ["1", "2", "3", str(case)] for case in range(9, 9 + saved_cases)})
    verify_m4._stamp(path, receipt)
    before = {case: result.copy() for case, result in receipt.get("retrieval_rankings", {}).items()}
    requests = []

    @contextmanager
    def hook(budget):
        nonlocal active_budget
        active_budget = budget
        yield

    active_budget = None

    def respond(request):
        data = json.loads(request.content) if request.content else None
        requests.append((request.method, request.url.path, data))
        headers = {"cache-control": "no-store"}
        disk = json.loads(path.read_text(encoding="utf-8"))
        if request.url.path.endswith("/search"):
            index = next(index for index, case in enumerate(verify_m4.RETRIEVAL_CASES, 1) if case[0] == data["query"])
            assert disk["step"] == f"retrieval {index}"
            active_budget.reserve(_embedding())
            ids = ["1", "2", "3", str(index)] if index <= 16 - misses else ["1", "2", "3", "4"]
            return httpx.Response(200, json=[passages[key] for key in ids], headers=headers)
        assert request.url.path == "/atlas/planning"
        if request.method == "POST":
            assert disk["step"] == verify_m4.PLANNING_STEP
            for _ in range(4):
                active_budget.reserve(_embedding())
            for ceiling in (800, 4200, 4200, 4200):
                active_budget.reserve(httpx.Request("POST", f"https://generativelanguage.googleapis.com/v1beta/models/"
                                                    f"{verify_m4.MODEL}:generateContent",
                                                    json={"generationConfig": {"maxOutputTokens": ceiling}}))
        return httpx.Response(200, json={"available": True, "workflow_status": "ready", "stage": "planning",
                                         "attempts": 0, "contract_revision_id": str(revision.id), "plan": None,
                                         "advance_id": None, "error_code": None}, headers=headers)

    @asynccontextmanager
    async def authenticated(*_):
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://in-process") as http:
            yield http, "/atlas", revision, None

    monkeypatch.setattr(verify_m4, "_authenticated_window", authenticated)
    monkeypatch.setattr(verify_m4, "_hook_provider", hook)
    monkeypatch.setattr(verify_m4, "snapshot", Mock())
    monkeypatch.setattr(verify_m4, "_resume_corpus", Mock(return_value=passages))
    readback = AsyncMock(return_value="verified-plan")
    monkeypatch.setattr(verify_m4, "_verify_plan", readback)
    used = verify_m4._resume_state(receipt, "reviewed")
    run = verify_m4.resume(None, None, {}, path, receipt, "reviewed", 0, passages, used)
    if plans:
        asyncio.run(run)
    else:
        with pytest.raises(ManagerError, match="threshold"):
            asyncio.run(run)

    searches = [data["query"] for method, route, data in requests if route.endswith("/search")]
    assert searches == [query for query, _ in verify_m4.RETRIEVAL_CASES[8 + saved_cases:]]
    plan_posts = [data for method, route, data in requests if method == "POST" and route == "/atlas/planning"]
    assert plan_posts == ([{"expected_revision_id": str(revision.id), "expected_attempt": 0}] if plans else [])
    assert readback.await_count == int(plans)
    assert receipt["head"] == verify_m4.LEGACY_HEAD and receipt["baseline"] == {"revision": verify_m4.PARENT}
    assert {case: receipt["retrieval_rankings"][case] for case in before} == before
    assert receipt["retrieval_evaluation"]["observed_hits"] == 8 - misses
    assert receipt["retrieval_evaluation"]["full_score"] == "inconclusive"
    assert (receipt["embedding_requests"], receipt["embedding_texts"]) == ((30, 38) if plans else (26, 34))
    assert (receipt["planning_requests"], receipt["output_ceiling"]) == ((4, 13_400) if plans else (0, 0))
