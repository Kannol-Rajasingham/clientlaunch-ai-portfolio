"""Offline knowledge evaluation and model-selected planning tool execution."""

import re
import socket
from collections import Counter
from contextlib import nullcontext
from hashlib import sha256
from io import StringIO
from json import loads
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
import httpx2
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from langchain_core.messages import AIMessage
from sqlalchemy.dialects.postgresql import dialect

from app.contract_analysis.review import Correction, correct_snapshot
from app.contract_analysis.schemas import ContractDependency, ManagerInputsV1, TrustedSourceV1
from app.contract_analysis.workflow import analyze_contract
from app.core.config import Settings
from app.db.authorization import ManagerContext
from app.db.document_records import DocumentError
from app.db.knowledge_records import KnowledgeRecords
from app.db.planning_records import _audit
from app.knowledge import CHUNK_CHARACTERS, EMBEDDING_DIMENSIONS, KnowledgeHit, chunk_pdf, embed_chunks, embed_search, validate_vector
from app.integrations.gemini import create_gemini_model
from app.integrations.gemini_embeddings import create_gemini_embeddings
from app.pdf_parser import ParsedPdf, PdfPage, parse_pdf
from app.planning import Candidate, PlanningError, PlanningProviderError, SearchCompanyKnowledge, generate_plan, validate_plan
from backend.scripts.atlas_evaluation import evaluate_atlas
from backend.scripts.synthetic_knowledge import CORPUS, RETRIEVAL_CASES, knowledge_pdf
from backend.scripts.synthetic_sows import atlas_sow
from backend.scripts.verify_contract_cycle import _correction
from backend.scripts.verify_m4 import ProviderBudget
from backend.tests.test_verify_contract_cycle import atlas_response


@pytest.fixture(scope="module")
def indexed_corpus():
    items = []
    for number, (key, (title, sections)) in enumerate(CORPUS.items(), 1):
        pdf = parse_pdf(knowledge_pdf(key))
        chunks = chunk_pdf(pdf)
        assert [(chunk.page, chunk.section) for chunk in chunks] == [(1, sections[0][0]), (2, sections[1][0])]
        for chunk in chunks:
            items.append(KnowledgeHit(
                chunk_id=UUID(int=100 * number + chunk.page), document_id=UUID(int=number),
                version_id=UUID(int=number + 10), version_no=1, title=title,
                page_start=chunk.page, page_end=chunk.page, section=chunk.section, text=chunk.text, similarity=1,
            ))
    return items


def lexical_vector(text):
    vector = [0.0] * EMBEDDING_DIMENSIONS
    for word, count in Counter(re.findall(r"[a-z]+", text.lower())).items():
        index = int.from_bytes(sha256(word.encode()).digest()[:4]) % EMBEDDING_DIMENSIONS
        vector[index] += count
    return validate_vector(vector)


def evaluate_search(items, query, top_k=4):
    vector = lexical_vector(query)
    return sorted(
        (item.model_copy(update={"similarity": sum(a * b for a, b in zip(vector, lexical_vector(item.text)))})
         for item in items),
        key=lambda hit: (-hit.similarity, hit.chunk_id),
    )[:top_k]


def test_labelled_offline_retrieval(indexed_corpus):
    labels = [(query, section) for query, section in RETRIEVAL_CASES if section is not None]
    assert len(indexed_corpus) == 16
    assert sum(any(item.section == expected for item in evaluate_search(indexed_corpus, query))
               for query, expected in labels) == len(labels) == 16


def test_every_task_implementing_a_required_dependency_follows_its_prerequisites(confirmed_atlas, indexed_corpus):
    facts = confirmed_atlas.facts.model_copy(deep=True)
    candidate = sample_candidate(facts)
    first, second, _ = [item for item in facts.facts if item.kind == "deliverables"]
    facts.dependencies.append(ContractDependency(
        dependent_id=second.id, prerequisite_id=first.id, kind="scope", required=True,
        phrase="The forecast depends on the data audit.", evidence_ids=first.evidence_ids,
    ))
    candidate.tasks.append(candidate.tasks[1].model_copy(update={"prerequisites": []}))
    with pytest.raises(PlanningError, match="missing_contract_dependency"):
        validate_plan(facts, candidate, indexed_corpus, 1, 0)


def test_chunk_windows_bound_long_lines_and_keep_page_provenance():
    text = "SECTION: Pipeline\n" + "needle " * 700
    pdf = ParsedPdf("5" * 64, 19, 2, (PdfPage(1, text), PdfPage(2, "portal " * 400)), len(text), "test", "1")
    chunks = chunk_pdf(pdf)
    assert chunk_pdf(pdf) == chunks and {chunk.page for chunk in chunks} == {1, 2}
    assert all(chunk.section == "Pipeline" and 0 < len(chunk.text) <= CHUNK_CHARACTERS for chunk in chunks)
    assert all("portal" not in chunk.text for chunk in chunks if chunk.page == 1)
    assert all("needle" not in chunk.text for chunk in chunks if chunk.page == 2)


@pytest.mark.parametrize("value", [[0] * EMBEDDING_DIMENSIONS, [1] * 768,
                                   [float("inf")] * EMBEDDING_DIMENSIONS, [True] * EMBEDDING_DIMENSIONS])
def test_rejects_wrong_dimension_zero_norm_nonfinite_and_boolean_embeddings(value):
    with pytest.raises(DocumentError, match="invalid_embedding"):
        validate_vector(value)


def test_index_embedding_batches_are_bounded_and_count_checked():
    chunks = chunk_pdf(parse_pdf(knowledge_pdf("ai-ml-playbook")))
    embedder = Mock()
    embedder.embed_passages.side_effect = lambda passages: [[2.0] + [0] * (EMBEDDING_DIMENSIONS - 1) for _ in passages]
    assert len(embed_chunks(embedder, "Playbook", chunks * 6)) == 12
    assert [len(call.args[0]) for call in embedder.embed_passages.call_args_list] == [5, 5, 2]
    embedder.embed_passages.side_effect = None
    embedder.embed_passages.return_value = []
    with pytest.raises(DocumentError, match="invalid_embedding"):
        embed_chunks(embedder, "Playbook", chunks)


def test_bge_query_instruction_and_passage_format_are_distinct():
    from app.integrations.local_embeddings import LocalEmbeddings

    encoder = LocalEmbeddings.__new__(LocalEmbeddings)
    vector = [2.0] + [0.0] * (EMBEDDING_DIMENSIONS - 1)
    encoder._encode = Mock(return_value=[vector])
    assert embed_search(encoder, "check lineage")[0] == 1.0
    encoder._encode.assert_called_once_with(["Represent this sentence for searching relevant passages: check lineage"])
    encoder._encode.reset_mock()
    chunk = chunk_pdf(parse_pdf(knowledge_pdf("ai-ml-playbook")))[0]
    assert embed_chunks(encoder, "Playbook", [chunk])[0][0] == 1.0
    encoder._encode.assert_called_once_with(["Playbook\n" + chunk.text])


@pytest.fixture(scope="module")
def confirmed_atlas():
    source = TrustedSourceV1(uuid4(), parse_pdf(atlas_sow()), ManagerInputsV1(client_name="Atlas Logistics"))
    model = Mock()
    model.bind.return_value.invoke.return_value = atlas_response(source)
    extracted = analyze_contract(source, model)
    correction = Correction.model_validate(_correction(extracted.facts, evaluate_atlas(extracted.facts)))
    return correct_snapshot(source, extracted, correction, uuid4(), uuid4())


def sample_candidate(facts):
    items = {item.id: item for item in facts.facts if item.state == "stated"}
    groups = [[], [], []]
    deliverables = [item.id for item in items.values() if item.kind == "deliverables"]
    for index, key in enumerate(deliverables):
        groups[index].append(key)
    for item in items.values():
        if item.kind in {"requirements", "scope_inclusions", "constraints", "acceptance_criteria"}:
            index = deliverables.index(item.target_id) if item.target_id in deliverables else 1
            groups[index].append(item.id)
    return Candidate.model_validate({
        "milestones": ["Data audit", "Forecast evaluation", "Dashboard handover"],
        "tasks": [{
            "title": title, "outcome": outcome, "milestone": number, "prerequisites": [number - 1] if number > 1 else [],
            "effort_minutes": 480, "skills": [skill], "requirements": groups[number - 1], "sources": [number],
        } for number, (title, outcome, skill) in enumerate((
            ("Audit dispatch records", "Produce the data quality report with missing periods flagged.", "Data engineering"),
            ("Evaluate the forecast", "Compare the forecast with the baseline and record acceptance metrics.", "Machine learning"),
            ("Walk through the dashboard", "Hand over the dashboard and complete a support walkthrough.", "Frontend engineering"),
        ), 1)],
        "assumptions": ["Audit effort assumes one extract."], "questions": ["Who owns support after handover?"],
    })


def tool(name=SearchCompanyKnowledge.__name__, query="data quality audit", top_k=1):
    return {"name": name, "args": {"query": query, "top_k": top_k}, "id": uuid4().hex}


def test_atlas_plan_executes_model_selected_tools_and_preserves_contract_sources(confirmed_atlas, indexed_corpus):
    facts = confirmed_atlas.facts
    candidate = sample_candidate(facts)
    model = Mock()
    finished = {"finish_reason": "STOP"}
    model.bind_tools.return_value.invoke.return_value = AIMessage(content="", response_metadata=finished, tool_calls=[
        tool(), tool(query="seasonal naive forecast baseline"), tool(query="operator handover alert runbook"),
    ])
    broken = candidate.model_copy(deep=True)
    broken.tasks[0].sources = [56]
    model.bind.return_value.invoke.side_effect = [
        AIMessage(content=broken.model_dump_json(), response_metadata=finished),
        AIMessage(content=candidate.model_dump_json(), response_metadata=finished),
    ]
    search = Mock(side_effect=lambda query, top_k: evaluate_search(indexed_corpus, query, top_k))
    saved, report = generate_plan(facts, model, search, lambda: None)
    assert [call.args[0] for call in search.call_args_list] == [
        "data quality audit", "seasonal naive forecast baseline", "operator handover alert runbook",
    ]
    assert report.retrieval_calls == 3 and report.repair_rounds == 1
    assert report.topological_order == [1, 2, 3]
    assert len([item for item in saved.requirements if item.kind == "deliverables" and report.coverage[item.id]]) == 3
    assert saved.bounds == facts.bounds
    assert len(saved.sources) == 3 and all("text" not in source.model_dump() for source in saved.sources)
    assert "invalid_plan_citation" in model.bind.return_value.invoke.call_args.args[0][1].content


@pytest.mark.parametrize("scenario", [
    "success", "draft_schema_rejected", "tool_unavailable", "tool_timeout", "tool_incomplete",
    "draft_incomplete", "draft_duplicate_keys",
])
def test_planner_and_bounded_embedding_sdk_wire(confirmed_atlas, indexed_corpus, monkeypatch, scenario):
    def blocked(*_args, **_kwargs):
        pytest.fail("Unexpected network during the intercepted Gemini test")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.delenv("GOOGLE_GENAI_HTTP_CLIENT", raising=False)
    monkeypatch.setattr("app.planning.MAX_REPAIRS", 0)
    settings = Settings(_env_file=None, gemini_api_key="synthetic-m4-key", gemini_model="gemini-3.8-flash")
    model = create_gemini_model(settings, thinking_level="low", allow_redirects=False, timeout_seconds=20)
    embedder = create_gemini_embeddings(settings, bounded=True)
    candidate = sample_candidate(confirmed_atlas.facts)
    for task in candidate.tasks:
        task.sources = [1]
    requests = []

    def intercept(request):
        assert request.headers["x-goog-api-key"] == "synthetic-m4-key"
        payload = loads(request.content)
        requests.append(payload)
        if request.url.path.endswith(":generateContent"):
            assert request.extensions["timeout"] == dict.fromkeys(("connect", "read", "write", "pool"), 20.0)
            assert request.headers["X-Server-Timeout"] == "20"
            is_selection = len(requests) == 1
            if is_selection:
                part = {"functionCall": {"name": SearchCompanyKnowledge.__name__, "args": {"query": "audit", "top_k": 1}}}
                declaration = payload["tools"][0]["functionDeclarations"][0]
                assert declaration["name"] == SearchCompanyKnowledge.__name__
                assert declaration["parameters"] == {"type": "OBJECT", "required": ["query"], "properties": {
                    "query": {"type": "STRING"}, "top_k": {"type": "INTEGER"},
                }}
                assert payload["toolConfig"]["functionCallingConfig"] == {
                    "mode": "ANY", "allowedFunctionNames": [SearchCompanyKnowledge.__name__],
                }
                if scenario == "tool_unavailable":
                    return httpx2.Response(503, json={"error": {
                        "code": 503, "status": "UNAVAILABLE", "message": "Synthetic private content.",
                    }})
                if scenario == "tool_timeout":
                    raise httpx2.ReadTimeout("Synthetic private content.", request=request)
            else:
                part = {"text": candidate.model_dump_json()}
                if scenario == "draft_duplicate_keys":
                    part["text"] = '{"milestones":[],' + part["text"][1:]
                assert payload["generationConfig"]["responseMimeType"] == "application/json"
                assert "tools" not in payload
                if scenario == "draft_schema_rejected":
                    return httpx2.Response(400, json={"error": {
                        "code": 400, "status": "INVALID_ARGUMENT",
                        "message": "responseJsonSchema exceeds state space. Synthetic private content.",
                    }})
            reason = "MAX_TOKENS" if scenario == ("tool_incomplete" if is_selection else "draft_incomplete") else "STOP"
            return httpx2.Response(200, json={"candidates": [
                {"content": {"role": "model", "parts": [part]}, "finishReason": reason},
            ]})
        assert "embed" in request.url.path.lower()
        assert "outputDimensionality" in str(payload)
        return httpx2.Response(200, json={"embeddings": [{"values": [1.0] + [0.0] * 767}]})

    budget = ProviderBudget(0)
    for client in (model.client, embedder.client.client):
        api_client = client._api_client
        transport = httpx2.MockTransport(intercept)
        monkeypatch.setattr(api_client._httpx_client, "_transport_for_url", lambda _url: transport)
        budget.hook(client)
    def search(query, top_k):
        assert query == "audit" and top_k == 1
        assert embedder.embed_query(query)[0] == 1.0
        return indexed_corpus[:1]

    if scenario == "success":
        draft, report = generate_plan(confirmed_atlas.facts, model, search, lambda: None)
        assert len(draft.sources) == 1 and report.retrieval_calls == 1
    elif scenario in {"tool_incomplete", "draft_incomplete", "draft_duplicate_keys"}:
        code = "invalid_planning_tool_call" if scenario == "tool_incomplete" else "invalid_plan_payload"
        with pytest.raises(PlanningError, match=code):
            generate_plan(confirmed_atlas.facts, model, search, lambda: None)
    else:
        with pytest.raises(PlanningProviderError) as failure:
            generate_plan(confirmed_atlas.facts, model, search, lambda: None)
        assert failure.value.code == "planning_unavailable"
        assert "Synthetic private content" not in str(failure.value)
        session = Mock()
        row = SimpleNamespace(id=uuid4(), organization_id=uuid4())
        manager = SimpleNamespace(profile_id=uuid4())
        _audit(session, row, manager, "planning_failed", uuid4(), uuid4(),
               error=failure.value.code, provider_failure=failure.value.failure)
        audit = session.execute.call_args.args[0].compile(dialect=dialect()).params
        diagnostic = audit["details"]["provider_failure"]
        assert diagnostic == {
            "draft_schema_rejected": dict(phase="draft", category="schema_complexity", http_status=400,
                                          provider_status="INVALID_ARGUMENT", exception_class="GoogleInvalidRequestError"),
            "tool_unavailable": dict(phase="tool_selection", category="server_error", http_status=503,
                                     provider_status="UNAVAILABLE", exception_class="GoogleAPIError"),
            "tool_timeout": dict(phase="tool_selection", category="timeout", http_status=None,
                                 provider_status=None, exception_class="ReadTimeout"),
        }[scenario]
        assert audit["result"] == "failed"
        assert "Synthetic private content" not in str(audit)
    if scenario.startswith("tool_"):
        assert len(requests) == 1
        assert (budget.embeddings, budget.planning, budget.output_ceiling) == (0, 1, 800)
    else:
        assert len(requests) == 3
        assert (budget.embeddings, budget.planning, budget.output_ceiling) == (1, 2, 5000)


@pytest.mark.parametrize(("fault", "code"), [
    ("cycle", "invalid_plan_dependency"), ("fake_requirement", "invalid_plan_requirement"),
    ("fake_citation", "invalid_plan_citation"), ("missing_deliverable", "incomplete_plan_coverage"),
    ("no_sources", "planning_insufficient_knowledge"),
])
def test_rejects_invalid_or_unsupported_atlas_drafts(confirmed_atlas, indexed_corpus, fault, code):
    candidate = sample_candidate(confirmed_atlas.facts)
    if fault == "cycle":
        candidate.tasks[0].prerequisites = [3]
    elif fault == "fake_requirement":
        candidate.tasks[0].requirements.append("D999")
    elif fault == "fake_citation":
        candidate.tasks[2].sources = [60]
    elif fault == "missing_deliverable":
        candidate.tasks[0].requirements = []
    elif fault == "no_sources":
        for task in candidate.tasks:
            task.sources = []
    with pytest.raises(PlanningError, match=code):
        validate_plan(confirmed_atlas.facts, candidate, indexed_corpus, 1, 0)


@pytest.mark.parametrize("mode", ["no_answer", "unexpected_tool", "too_many", "blocked"])
def test_tool_scope_and_no_answer_stop_before_drafting(confirmed_atlas, mode):
    facts = confirmed_atlas.facts.model_copy(deep=True)
    model = Mock()
    calls = [tool()] * (5 if mode == "too_many" else 1)
    if mode == "unexpected_tool":
        calls = [tool(name="run_sql")]
    if mode == "blocked":
        facts.gates.planning_blocked = True
    model.bind_tools.return_value.invoke.return_value = AIMessage(content="", tool_calls=calls,
                                                                 response_metadata={"finish_reason": "STOP"})
    search = Mock(return_value=[])
    with pytest.raises(PlanningError):
        generate_plan(facts, model, search, lambda: None)
    assert search.call_count == int(mode == "no_answer")
    model.bind.assert_not_called()


def test_embedding_transport_failure_is_distinct_from_missing_knowledge(confirmed_atlas):
    model = Mock()
    model.bind_tools.return_value.invoke.return_value = AIMessage(
        content="", tool_calls=[tool()], response_metadata={"finish_reason": "STOP"},
    )
    embedder = Mock()
    embedder.embed_query.side_effect = httpx2.ConnectError("synthetic private connection detail")
    with pytest.raises(PlanningProviderError, match="planning_retrieval_unavailable") as failure:
        generate_plan(confirmed_atlas.facts, model, lambda query, _k: embed_search(embedder, query), lambda: None)
    diagnostic = failure.value.failure
    assert diagnostic.phase == "retrieval_embedding"
    assert diagnostic.details.category == "transport"
    assert diagnostic.details.exception_class == "ConnectError"
    assert "private connection detail" not in repr(diagnostic)
    model.bind.assert_not_called()


def test_database_retrieval_uses_scoped_compatible_version_and_bounded_exact_cosine(monkeypatch):
    manager = ManagerContext(uuid4(), uuid4(), uuid4(), "Synthetic", "manager", "Synthetic")
    records = KnowledgeRecords(Mock(), manager)
    session = Mock()
    monkeypatch.setattr(records, "_transaction", lambda: nullcontext(session))
    monkeypatch.setattr(records, "_authorize", Mock())
    session.execute.return_value.mappings.return_value = []
    assert records.search([1.0] + [0] * (EMBEDDING_DIMENSIONS - 1), 4) == []
    compiled = session.execute.call_args.args[0].compile(dialect=dialect())
    sql = str(compiled)
    assert "extensions.<=>" in sql and "extensions.vector(384)" in sql and "embedding_bge IS NOT NULL" in sql
    assert "document_chunks.organization_id =" in sql and manager.organization_id in compiled.params.values()
    assert "document_versions.is_active" in sql and "document_versions.embedding_model =" in sql
    assert "documents.archived_at IS NULL" in sql and "LIMIT" in sql and 4 in compiled.params.values()


def test_candidate_migration_sql_does_not_connect_or_expand_managed_schema_access(monkeypatch):
    def reject(*_args, **_kwargs):
        pytest.fail("Offline migration opened a session")

    output = StringIO()
    monkeypatch.setattr("psycopg.connect", reject)
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=output)
    candidate = ScriptDirectory.from_config(config).get_revision("b8e4c2a671d0")
    assert candidate.down_revision == "9a4f71c2e605"
    command.upgrade(config, "9a4f71c2e605:b8e4c2a671d0", sql=True)
    sql = output.getvalue()
    assert "extensions.vector(768)" in sql and "CHECK (kind = 'knowledge')" in sql
    assert "REFERENCES clientlaunch.contract_revisions (organization_id, initiation_id, id)" in sql
    assert "GRANT USAGE" not in sql and all("DELETE" not in line for line in sql.splitlines() if line.startswith("GRANT"))
    assert "UPDATE (is_active)" in sql and "UPDATE ON TABLE" not in sql
    assert "GRANT SELECT ON TABLE clientlaunch.document_chunks, clientlaunch.proposal_revisions" in sql


def test_local_embedding_migration_is_additive_and_has_a_guarded_downgrade():
    output = StringIO()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=output)
    command.upgrade(config, "e31a9d4726bf:4f786df102a8", sql=True)
    sql = output.getvalue()
    assert "ADD COLUMN embedding_bge extensions.vector(384)" in sql
    assert "(embedding IS NULL) <> (embedding_bge IS NULL)" in sql
    assert "GRANT INSERT (embedding_bge) ON clientlaunch.document_chunks TO clientlaunch_runtime" in sql
    assert "BEFORE INSERT OR UPDATE OF" in sql and "SECURITY DEFINER" not in sql
    assert "DELETE FROM" not in sql and "UPDATE clientlaunch.document_chunks" not in sql
    output.seek(0)
    output.truncate()
    command.downgrade(config, "4f786df102a8:e31a9d4726bf", sql=True)
    assert output.getvalue().index("downgrade would invalidate retained knowledge versions") < output.getvalue().index(
        "DROP COLUMN embedding_bge"
    )
