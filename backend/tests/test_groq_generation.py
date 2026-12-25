"""Exercise the four production graphs against Groq's mocked HTTP contract."""

import asyncio
import json
import socket
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from langchain_core.messages import HumanMessage
from pydantic import SecretStr
from sqlalchemy.dialects import postgresql

from app.allocation import AllocationError, propose_assignments
from app.communication import Presentation, run_communication_agent
from app.contract_analysis.provider_errors import describe_provider_error
from app.contract_analysis.workflow import analyze_contract
from app.core.config import Settings
from app.db import email_delivery, project_records
from app.db.communication_records import CommunicationStatus, EmailDraft
from app.db.contract_records import ContractError, RevisionSnapshot
from app.db.planning_records import SavedPlan
from app import planning_processing
from app.db.staffing_records import StaffedData, StaffedProposal
from app.integrations import brevo
from app.integrations.generation import create_generation_model, generation_available
from app.integrations.groq import MODEL, URL, GroqGeneration, GroqProviderError
from app.knowledge import EMBEDDING_DIMENSIONS, SearchEmbeddingError, embed_search, knowledge_embedder
from app.planning import PlanningError, generate_plan
from app.scheduling import project_window, schedule_plan
from backend.scripts import verify_contract_analysis as qualification
from backend.scripts import verify_integration as integration
from backend.scripts import verify_m5
from backend.scripts.atlas_evaluation import COMMENCEMENT, evaluate_atlas
from backend.scripts.contract_analysis_evaluation import verify_evidence
from backend.tests.test_grounded_planning import confirmed_atlas, evaluate_search, indexed_corpus, sample_candidate  # noqa: F401
from backend.tests.test_staffing import atlas_staffing  # noqa: F401
from backend.tests.test_verify_contract_cycle import atlas_response


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    local_connect = socket.socket.connect

    def blocked(*_args, **_kwargs):
        pytest.fail("Unexpected network in the Groq test")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    return local_connect


def _response(*, content=None, tool=None, reason=None, input_tokens=600, completion_tokens=200):
    message = {"role": "assistant", "content": content, "reasoning": "synthetic reasoning to discard"}
    if tool:
        name, args = tool
        message["tool_calls"] = [{
            "id": "call_synthetic", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }]
    return httpx.Response(200, json={
        "choices": [{"index": 0, "finish_reason": reason or ("tool_calls" if tool else "stop"), "message": message}],
        "usage": {"prompt_tokens": input_tokens, "completion_tokens": completion_tokens,
                  "total_tokens": input_tokens + completion_tokens, "completion_tokens_details": {"reasoning_tokens": 80}},
    })


def _model(responses, *, timeout=30, budget=7500):
    requests = []
    remaining = iter(responses)

    def transport(request):
        assert str(request.url) == URL and request.method == "POST"
        assert request.headers["authorization"] == "Bearer synthetic-only"
        assert request.extensions["timeout"]["read"] == timeout
        body = json.loads(request.content)
        requests.append(body)
        assert body["model"] == MODEL and body["reasoning_effort"] == "low"
        assert body["include_reasoning"] is body["stream"] is False
        assert {message["role"] for message in body["messages"]} <= {"system", "user"}
        assert not {"tools", "tool_choice", "parallel_tool_calls"} & body.keys()
        assert body["response_format"]["json_schema"]["strict"] is True
        return next(remaining)

    return GroqGeneration(SecretStr("synthetic-only"), timeout, budget, transport=httpx.MockTransport(transport)), requests


def _staffable_answer(candidate):
    from app.scheduling import skill_key

    body = candidate.model_dump(mode="json")
    chosen = [skill_key(item.skills[0]) for item in candidate.tasks]
    groups = list(dict.fromkeys(chosen))
    slots = groups + [groups[0]] * (4 - len(groups))
    for task, skill in zip(body["tasks"], chosen, strict=True):
        task.pop("skills")
        task["skill_group"] = slots.index(skill) + 1
    return body | {f"skill_{number}": skill for number, skill in enumerate(slots, 1)}


def test_provider_setting_loads_unprefixed_key_without_gemini_fallback(tmp_path, monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    env = tmp_path / ".env"
    env.write_text("GROQ_API_KEY=synthetic-groq-only\nCLIENTLAUNCH_GENERATION_PROVIDER=groq\n", encoding="utf-8")
    settings = Settings(_env_file=env)
    assert generation_available(settings, None)
    assert settings.groq_api_key.get_secret_value() == "synthetic-groq-only"
    assert "synthetic-groq-only" not in repr(settings) + settings.model_dump_json()
    gemini = Mock()
    assert isinstance(create_generation_model(settings, None, 30, gemini), GroqGeneration)
    with pytest.raises(GroqProviderError, match="configuration"):
        create_generation_model(settings.model_copy(update={"groq_api_key": None}), "gemini-fixture", 30, gemini)
    gemini.assert_not_called()


def test_groq_atlas_analysis_and_qualification_match_exact_evidence(monkeypatch, capsys):
    [source] = qualification.fixture_sources((qualification.ATLAS,))
    answer = json.loads(atlas_response(source).content)
    # Strict schemas require every field. The local model still understands historical responses with defaults.
    for record in answer["records"]:
        record.setdefault("support", [])
    model, requests = _model([_response(content=json.dumps(answer)), _response(content=json.dumps(answer))], timeout=90)
    result = analyze_contract(source, model)
    assert evaluate_atlas(result.facts).matched == 19
    assert verify_evidence(source, result.facts, result.evidence)
    [wire] = requests
    assert wire["max_completion_tokens"] == 2560
    system, document = wire["messages"]
    assert "use the matching subspan ID as span" in system["content"]
    assert "Omit project_name unless the document names the project" in system["content"]
    catalog = json.loads(document["content"])
    assert catalog["selections"] == {
        "P1-S001-C001": "Atlas Logistics",
        "P1-S001-C002": "Nexora Technologies",
    }
    assert all(name in catalog["spans"]["P1-S001"] for name in catalog["selections"].values())
    assert result.facts.identity.project_name.state == "missing"
    schema = wire["response_format"]["json_schema"]["schema"]
    row = schema["$defs"]["SourceSelection"]
    assert row["additionalProperties"] is False and set(row["required"]) == {"kind", "span", "support"}

    monkeypatch.setattr(qualification, "Settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr(qualification, "create_generation_model", lambda *_: model)
    assert qualification.main(["--provider", "groq", "--atlas-only", "--timeout-90-seconds",
                               "--confirm-live", "--confirm-free-tier"]) == 0
    assert len(requests) == 2 and "synthetic reasoning" not in capsys.readouterr().out


def test_fresh_sow_with_verified_commencement_keeps_evidence_and_enters_planning():
    [original] = qualification.fixture_sources((qualification.ATLAS,))
    source = replace(original, manager_inputs=original.manager_inputs.model_copy(update={"commencement": COMMENCEMENT}))
    response = json.loads(atlas_response(source).content)
    for record in response["records"]:
        record.setdefault("support", [])
    model, requests = _model([_response(content=json.dumps(response))], timeout=90)
    result = analyze_contract(source, model)
    assert evaluate_atlas(result.facts, corrected=True).matched == 19
    assert verify_evidence(source, result.facts, result.evidence) and len(requests) == 1


@pytest.mark.parametrize("kind", ["project_name", "client_name", "provider_name", "contract_reference"])
def test_groq_rejects_structurally_valid_identity_using_atlas_party_heading(kind):
    [source] = qualification.fixture_sources((qualification.ATLAS,))
    answer = {"records": [{"kind": kind, "span": "P1-S001", "support": []}]}
    model, requests = _model([_response(content=json.dumps(answer))])

    report, _ = qualification.check_fixture(qualification.ATLAS, source, model, model_name=MODEL)

    assert len(requests) == 1
    assert report["provider"]["outcome"] == "response_received"
    assert report["failure_code"] == "invalid_evidence" and report["failure_stage"] == "validation"
    [problem] = report["validation_errors"]
    assert problem["rule"] == "evidence.imprecise_identity"
    assert (problem["location"], problem["evidence_reference"], problem["page"]) == (("records", 0, "span"), 1, 1)


@pytest.mark.parametrize("timeline_first", [False, True])
def test_groq_atlas_duplicate_timeline_selections_keep_one_linked_deadline(timeline_first):
    [source] = qualification.fixture_sources((qualification.ATLAS,))
    records = json.loads(atlas_response(source).content)["records"]
    for record in records:
        record["support"] = []
    duplicates = [{"kind": "timeline", "span": row["span"], "support": []}
                  for row in records if row["kind"] == "deliverables"]
    payload = {"records": duplicates + records if timeline_first else records + duplicates}
    model, requests = _model([_response(content=json.dumps(payload))])

    result = analyze_contract(source, model)
    evaluation = evaluate_atlas(result.facts)
    assert evaluation.matched == evaluation.expected == 19, evaluation.incorrect
    assert verify_evidence(source, result.facts, result.evidence) and len(result.evidence.spans) == 12
    deadlines = [time for time in result.facts.timeline if time.relation == "due"]
    assert len(deadlines) == 3 and all(time.target_id and time.resolved_date for time in deadlines)
    assert {issue.code for issue in result.facts.missing_information if issue.blocks} == {"commencement_missing"}
    assert len(requests) == 1


def test_groq_planning_uses_scoped_retrieval_then_strict_draft(confirmed_atlas, indexed_corpus):
    facts = confirmed_atlas.facts
    candidate = sample_candidate(facts)
    queries = ["contract data quality", "contract forecast metrics", "contract dashboard handover"]
    model, requests = _model([
        _response(content=json.dumps({"searches": [{"query": query, "top_k": 1} for query in queries]})),
        _response(content=candidate.model_dump_json(), input_tokens=1900, completion_tokens=800),
    ], timeout=20)
    search = Mock(side_effect=lambda query, _top_k: [indexed_corpus[queries.index(query)]])
    plan, report = generate_plan(facts, model, search, lambda: None)
    assert report.retrieval_calls == 3 and len(plan.sources) == 3
    assert plan.bounds == facts.bounds and report.topological_order == [1, 2, 3]
    assert [call.args for call in search.call_args_list] == [(query, 1) for query in queries]
    assert [wire["max_completion_tokens"] for wire in requests] == [768, 2048]
    selection, draft = (wire["response_format"]["json_schema"] for wire in requests)
    assert (selection["name"], draft["name"]) == ("SearchKnowledgeBatch", "Candidate")
    schema = selection["schema"]
    assert schema["required"] == ["searches"] and schema["additionalProperties"] is False
    assert set(schema["$defs"]["SearchCompanyKnowledge"]["required"]) == {"query", "top_k"}


@pytest.mark.parametrize("response", [
    _response(tool=("SearchKnowledgeBatch", {"searches": [{"query": "data quality", "top_k": 1}]})),
    _response(content='{"searches":[{"query":"data quality","top_k":1,"top_k":2}]}'),
    _response(content='{"searches":[{"query":"data quality","top_k":99}]}'),
    _response(content='{"searches":[]}'),
])
def test_groq_planning_rejects_untrusted_selection_before_embedding(confirmed_atlas, response):
    model, requests = _model([response])
    search = Mock()
    with pytest.raises(PlanningError, match="invalid_planning_tool_call"):
        generate_plan(confirmed_atlas.facts, model, search, lambda: None)
    assert len(requests) == 1
    search.assert_not_called()


@pytest.mark.parametrize("outside_scope", [False, True])
def test_groq_allocation_allows_only_scoped_employees(atlas_staffing, outside_scope):
    facts, draft, _, assignments, resources = atlas_staffing
    window = project_window(facts)
    ids = [str(item.employee_id) for item in assignments]
    skills = [task.skills[0] for task in draft.tasks]
    selected = [str(uuid4())] if outside_scope else ids
    model, requests = _model([
        _response(content=json.dumps({"searches": [{"skills": [skill]} for skill in skills]})),
        _response(content=json.dumps({
            "employee_ids": selected, "start": str(window.start), "end": str(window.start),
        })),
        _response(content=json.dumps({"assignments": [item.model_dump(mode="json") for item in assignments]})),
    ])
    find = Mock(side_effect=[[{"id": identity, "skills": [skill]}] for identity, skill in zip(ids, skills, strict=True)])
    availability = Mock(return_value=[{"id": identity, "weekly_minutes": 2400, "remaining_minutes_by_workday": [480]}
                                      for identity in ids])
    if outside_scope:
        with pytest.raises(AllocationError, match="allocation_invalid_tool"):
            propose_assignments(draft, window, model, find, availability, lambda: None)
        availability.assert_not_called()
        assert len(requests) == 2
    else:
        result = propose_assignments(draft, window, model, find, availability, lambda: None)
        assert result == assignments and schedule_plan(facts, draft, result, resources, {}).feasible
        assert [wire["max_completion_tokens"] for wire in requests] == [768, 768, 1536]
        assert all(identity in str(requests[-1]["messages"]) for identity in ids)
    assert [wire["response_format"]["json_schema"]["name"] for wire in requests[:2]] == [
        "FindEmployeesBatch", "CheckEmployeeAvailability",
    ]


def test_groq_planning_repairs_unstaffable_skill_without_dropping_contract_evidence(confirmed_atlas, indexed_corpus):
    from app.scheduling import skill_key

    facts = confirmed_atlas.facts
    candidate = sample_candidate(facts)
    roster = tuple(frozenset(skill_key(skill) for skill in task.skills) for task in candidate.tasks)
    answer = _staffable_answer(candidate)
    unsupported = answer | {"skill_1": "invented-role"}
    model, wires = _model([
        _response(content=json.dumps({"searches": [{"query": "data engineering", "top_k": 3}]})),
        _response(content=json.dumps(unsupported)),
        _response(content=json.dumps(answer)),
    ])
    draft, report = generate_plan(facts, model, lambda *_: indexed_corpus[:3], lambda: None, roster_skills=roster)
    assert report.repair_rounds == 1 and draft.timeline == facts.timeline and draft.bounds == facts.bounds
    assert draft.requirements == [fact for fact in facts.facts if fact.state == "stated"]
    assert all(len(task.skills) == 1 and any(set(task.skills) <= group for group in roster) for task in draft.tasks)
    assert json.loads(wires[-1]["messages"][-1]["content"])["repair_feedback"] == "invalid_plan_payload"
    schema = wires[-1]["response_format"]["json_schema"]["schema"]
    assert set(schema["properties"]["skill_1"]["enum"]) == set().union(*roster)


@pytest.mark.parametrize("reason", ["stop", "length", "content_filter"])
def test_groq_communication_uses_only_summary_counts(confirmed_atlas, reason):
    model, requests = _model([_response(content=Presentation(tone="formal").model_dump_json(), reason=reason)])
    contract = RevisionSnapshot(uuid4(), 1, confirmed_atlas.facts, confirmed_atlas.evidence)
    if reason == "stop":
        assert run_communication_agent(model, "kickoff", None, contract, check_active=lambda: None)[
            "selection"
        ].tone == "formal"
    else:
        with pytest.raises(ContractError, match="communication_unavailable"):
            run_communication_agent(model, "kickoff", None, contract, check_active=lambda: None)
    [wire] = requests
    assert wire["max_completion_tokens"] == 512
    assert wire["response_format"]["json_schema"]["name"] == "Presentation"
    assert "Atlas" not in str(wire["messages"])


@pytest.mark.parametrize(("status", "category"), [
    (307, "request_rejected"), (401, "authentication"), (429, "quota_or_rate_limit"),
    (503, "server_error"), (504, "timeout"),
])
def test_groq_diagnostics_never_preserve_the_body_or_follow_redirects(status, category):
    model, requests = _model([httpx.Response(status, text="synthetic private body",
                                            headers={"Location": "https://unapproved.invalid/"})])
    with pytest.raises(GroqProviderError) as failure:
        model.bind(Presentation, cap=512).invoke([HumanMessage(content="synthetic private prompt")])
    details = describe_provider_error(failure.value)
    assert len(requests) == 1 and details.category == category
    assert details.http_status == (status if status >= 400 else None)
    assert "private" not in str(failure.value) + repr(details)


@pytest.mark.parametrize(("code", "param", "expected"), [
    ("tool_use_failed", "tool_choice", "tool_use_failed:tool_choice"),
    ("json_validate_failed", None, "json_validate_failed"),
    ("unknown private code", "private contract", None),
    ("tool_use_failed", "private contract", "tool_use_failed"),
])
def test_groq_400_only_retains_allowlisted_diagnostics(code, param, expected):
    model, requests = _model([httpx.Response(400, json={"error": {
        "code": code, "param": param, "message": "private response", "failed_generation": "private text",
    }})])
    with pytest.raises(GroqProviderError) as failure:
        model.bind(Presentation, cap=512).invoke([HumanMessage(content="synthetic private prompt")])
    details = describe_provider_error(failure.value)
    assert details.provider_status == expected and details.http_status == 400
    assert len(requests) == 1 and "private" not in repr(details)


def test_groq_blocks_oversized_input_and_uses_reported_reasoning_in_remaining_budget():
    model, requests = _model([_response(content=Presentation().model_dump_json(), input_tokens=1200,
                                       completion_tokens=400)], budget=2048)
    bound = model.bind(Presentation, cap=512)
    with pytest.raises(GroqProviderError, match="context_limit"):
        bound.invoke([HumanMessage(content="synthetic" * 1000)])
    assert not requests
    reply = bound.invoke([HumanMessage(content="synthetic")])
    assert reply.usage_metadata["output_tokens"] == 400 and "reasoning to discard" not in repr(reply)
    with pytest.raises(GroqProviderError, match="local_budget"):
        bound.invoke([HumanMessage(content="synthetic")])
    assert len(requests) == 1


def test_groq_paced_workflow_keeps_minute_and_operation_limits(monkeypatch):
    from app.integrations import groq

    responses = [_response(content=Presentation().model_dump_json(), input_tokens=1200, completion_tokens=400)
                 for _ in range(2)]
    model, requests = _model(responses, budget=2048)
    now = [100.0]
    monkeypatch.setattr(groq, "monotonic", lambda: now[0])
    pause = Mock(side_effect=lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setattr(groq, "sleep", pause)
    check = Mock()
    model.pace_workflow(check)
    bound = model.bind(Presentation, cap=512)
    for _ in range(2):
        bound.invoke([HumanMessage(content="synthetic")])
    pause.assert_called_once_with(groq.RATE_WINDOW_SECONDS)
    check.assert_called_once()
    with pytest.raises(GroqProviderError, match="local_budget") as failure:
        bound.invoke([HumanMessage(content="synthetic" * 100)])
    audit = describe_provider_error(failure.value).audit_fields("draft")
    assert audit["budget"]["operation_spent"] == 3200 and audit["budget"]["operation_budget"] == 4096
    assert audit["budget"]["completion_cap"] == 512 and len(requests) == 2


@pytest.mark.parametrize("output", [[], [1.0], [float("nan")] * EMBEDDING_DIMENSIONS])
def test_local_embedding_diagnostics_reject_invalid_output_without_values(output):
    embedder = Mock()
    embedder.embed_query.return_value = output
    with pytest.raises(SearchEmbeddingError) as failure:
        embed_search(embedder, "private synthetic query")
    details = failure.value.details
    assert details.category == "invalid_embedding" and details.http_status is None
    assert "private" not in repr(details) and "nan" not in repr(details)


def test_stabilization_workflow_from_grounded_plan_through_controlled_message(
    atlas_staffing, confirmed_atlas, indexed_corpus, monkeypatch, no_network,
):
    facts, staffing_fixture, _, assignments, resources = atlas_staffing
    contract = RevisionSnapshot(uuid4(), 1, facts, confirmed_atlas.evidence)
    candidate = sample_candidate(facts)
    candidate.tasks[2].skills = staffing_fixture.tasks[2].skills
    plan_model, plan_wire = _model([
        _response(content=json.dumps({"searches": [{"query": "dispatch audit forecast dashboard", "top_k": 3}]}),
                  input_tokens=1300, completion_tokens=150),
        _response(content=json.dumps(_staffable_answer(candidate)), input_tokens=2200, completion_tokens=650),
    ], timeout=20)
    settings = Settings(_env_file=None, brevo_api_key="synthetic-mail",
                        brevo_sender_email="sender@example.test", brevo_sender_name="Synthetic Team",
                        brevo_test_recipient="recipient@example.test")
    query = "dispatch audit forecast dashboard"
    if (settings.bge_model_dir / "model.onnx").is_file():
        expected = embed_search(knowledge_embedder(settings), query)
    else:
        expected = [1.0] + [0.0] * (EMBEDDING_DIMENSIONS - 1)
        encoder = Mock()
        encoder.embed_query.return_value = expected
        monkeypatch.setattr(planning_processing, "knowledge_embedder", lambda _: encoder)
    manager_context = Mock(organization_id=uuid4())
    knowledge = planning_processing.KnowledgeRecords(Mock(), manager_context)
    knowledge.has_index = Mock(return_value=True)
    search_session = Mock()
    search_session.execute.return_value.mappings.return_value = [
        hit.model_dump() for hit in evaluate_search(indexed_corpus, query, 3)
    ]

    @contextmanager
    def knowledge_transaction():
        yield search_session

    monkeypatch.setattr(knowledge, "_transaction", knowledge_transaction)
    monkeypatch.setattr(knowledge, "_authorize", Mock())
    monkeypatch.setattr(planning_processing, "KnowledgeRecords", lambda *_: knowledge)
    monkeypatch.setattr(planning_processing, "create_generation_model", lambda *_: plan_model)
    monkeypatch.setattr(planning_processing, "_roster_skills", lambda *_: tuple(item.skills for item in resources.values()))
    monkeypatch.setattr(planning_processing, "create_execution_engine", Mock())
    monkeypatch.setattr(planning_processing, "from_thread", Mock())
    advance = Mock(source=contract)

    @contextmanager
    def planning_advance(*_):
        yield advance

    monkeypatch.setattr(planning_processing, "planning_advance", planning_advance)
    planning_processing.execute_planning(settings, Mock(), manager_context, uuid4(), contract.id, 0, None, AsyncMock())
    advance.fail.assert_not_called()
    draft, validation = advance.publish.call_args.args
    query_sql = search_session.execute.call_args.args[0].compile(dialect=postgresql.dialect())
    vector = next(value for value in query_sql.params.values() if isinstance(value, str) and value.startswith("["))
    assert json.loads(vector) == pytest.approx(expected)
    assert "extensions.vector(384)" in str(query_sql) and "embedding_bge" in str(query_sql)
    assert len(plan_wire) == 2 and len(draft.sources) == 3
    base = SavedPlan(id=uuid4(), contract_revision_id=contract.id, revision_no=1, draft=draft, validation=validation)
    window = project_window(facts)
    skills = [item.skills[0] for item in draft.tasks]
    employee_ids = [str(item.employee_id) for item in assignments]
    # The selection is bounded to a legal subwindow. Keep the deterministic scheduler on the full plan window.
    end = min(window.deadline, window.start + timedelta(days=41))
    allocator, allocation_wire = _model([
        _response(content=json.dumps({"searches": [{"skills": [skill]} for skill in skills]})),
        _response(content=json.dumps({"employee_ids": employee_ids, "start": str(window.start), "end": str(end)})),
        _response(content=json.dumps({"assignments": [item.model_dump(mode="json") for item in assignments]})),
    ])
    find = Mock(side_effect=[[{"id": identity, "skills": [skill]}] for identity, skill in zip(employee_ids, skills, strict=True)])
    capacity = Mock(return_value=[{"id": identity, "weekly_minutes": 2400, "remaining_minutes_by_workday": [480]}
                                  for identity in employee_ids])
    selected = propose_assignments(draft, window, allocator, find, capacity, lambda: None)
    context = json.loads(allocation_wire[-1]["messages"][2]["content"])
    assert context["availability"]["start"] == str(window.start) and context["availability"]["end"] == str(end)
    schedule = schedule_plan(facts, draft, selected, resources, {})
    assert schedule.feasible
    proposed = StaffedProposal(id=uuid4(), revision_no=2, contract_revision_id=contract.id, source="allocation",
                               plan=StaffedData(base_plan_id=base.id, preceding_revision_id=base.id, draft=draft,
                                                assignments=selected, schedule=schedule), validation=validation,
                               decision=None, approvable=True, needs_reschedule=False, employee_names={})
    records = {}
    row = SimpleNamespace(id=uuid4(), organization_id=uuid4(), client_id=uuid4(), workflow_status="waiting",
                          stage="proposal_review", pending_action="proposal_review")
    manager = SimpleNamespace(profile_id=uuid4())
    session = Mock()

    def execute(statement, values=None):
        if statement.is_insert:
            records.setdefault(statement.table.name, []).extend(values or [statement.compile(dialect=postgresql.dialect()).params])
        else:
            return Mock(one_or_none=Mock(return_value=None), mappings=Mock(return_value=[source.model_dump() for source in draft.sources]))

    session.execute.side_effect = execute
    session.scalar.return_value = None
    session.scalars.return_value.all.return_value = list(resources)

    @contextmanager
    def transaction(_engine):
        yield session

    source = SimpleNamespace(contract=contract, base=base, latest=proposed)
    monkeypatch.setattr(project_records, "contract_transaction", transaction)
    monkeypatch.setattr(project_records, "authorize", Mock())
    monkeypatch.setattr(project_records, "initiation", Mock(return_value=row))
    monkeypatch.setattr(project_records, "extraction_source", Mock())
    monkeypatch.setattr(project_records, "staffing_source", Mock(return_value=source))
    monkeypatch.setattr(project_records, "read_staffed", Mock(return_value=proposed))
    monkeypatch.setattr(project_records, "resource_directory", Mock(return_value=resources))
    monkeypatch.setattr(project_records, "committed_minutes", Mock(return_value={}))
    approval = project_records.decide_proposal(None, manager, row.id, proposed.id, "approve")
    assignments_by_task = {value["task_id"]: value for value in records["task_assignments"]}
    project = project_records.ProjectDetail.model_validate(records["projects"][0] | {
        "created_at": datetime(2027, 4, 5, tzinfo=timezone.utc), "milestones": records["milestones"],
        "tasks": [value | {"employee_id": assigned["employee_id"], "employee_name": resources[assigned["employee_id"]].name,
                           "prerequisites": [edge["prerequisite_task_id"] for edge in records["task_dependencies"]
                                             if edge["task_id"] == value["id"]],
                           "reservations": [{"date": entry["work_date"], "minutes": entry["minutes"]}
                                            for entry in records["capacity_reservations"] if entry["assignment_id"] == assigned["id"]]}
                  for value in records["tasks"] for assigned in [assignments_by_task[value["id"]]]],
    })
    assert approval.project_id == project.id and row.stage == "communication"
    verify_m5._verify_project(project, proposed, {"initiation_id": str(row.id)})

    communication, communication_wire = _model([_response(content=Presentation(detail="detailed").model_dump_json())])
    result = run_communication_agent(communication, "kickoff", project, contract, contact_name="Synthetic Recipient",
                                     check_active=lambda: None)
    message = result["message"]
    email = EmailDraft(id=uuid4(), contract_revision_id=contract.id, clarification_id=None, project_id=project.id,
                       purpose="kickoff", slot_key="kickoff", revision_no=1, recipient=settings.brevo_test_recipient,
                       subject=message.subject, body=message.body, selection=result["selection"], created_at=project.created_at)
    assert len(communication_wire) == 1 and result["report"].project == project
    wire = Mock(return_value=httpx.Response(201, json={"messageId": "<probe-id@transactional.example>"}))
    delivery = {}
    email_session = Mock()

    def email_execute(statement):
        if statement.is_insert and statement.table.name == "email_deliveries":
            values = statement.compile(dialect=postgresql.dialect()).params
            delivery.update(values, status="pending", dispatch_claimed_at=None, provider_message_id=None,
                            accepted_at=None, delivered_at=None, last_error_code=None, updated_at=project.created_at)
        return Mock(one_or_none=Mock(return_value=None))

    @contextmanager
    def email_transaction(_engine):
        yield email_session

    def update_delivery(_session, _row, identity, **values):
        assert identity == delivery["id"]
        delivery.update({key: project.created_at if key in {"dispatch_claimed_at", "accepted_at"} else value
                         for key, value in values.items()})

    email_session.execute.side_effect = email_execute
    monkeypatch.setattr(email_delivery, "contract_transaction", email_transaction)
    monkeypatch.setattr(email_delivery, "authorize", Mock())
    monkeypatch.setattr(email_delivery, "initiation", Mock(return_value=row))
    monkeypatch.setattr(email_delivery, "draft_by_id", Mock(return_value=email))
    monkeypatch.setattr(email_delivery, "latest_draft", Mock(return_value=email))
    monkeypatch.setattr(email_delivery, "email_source", Mock(return_value=SimpleNamespace(
        contract=contract, project=project, contact=("Synthetic Recipient", email.recipient), question=None,
    )))
    monkeypatch.setattr(email_delivery, "delivery_record", lambda *_: delivery or None)
    monkeypatch.setattr(email_delivery, "_update_intent", update_delivery)
    approver = Mock()
    monkeypatch.setattr(email_delivery, "_authorize_approver", approver)
    monkeypatch.setattr(email_delivery, "dispatch_transactional_email",
                        lambda prepared: brevo.dispatch_transactional_email(prepared, transport=httpx.MockTransport(wire)))
    with pytest.raises(ContractError, match="email_not_approved"):
        email_delivery.send_email(None, settings, manager, row.id, email.id)
    approved = email_delivery.decide_email(None, settings, manager, row.id, email.id, "approve")
    assert approved.delivery.status == "pending" and approved.draft_id == email.id
    with pytest.raises(ContractError, match="email_configuration"):
        email_delivery.send_email(None, settings, manager, row.id, email.id)
    wire.assert_not_called()
    enabled = settings.model_copy(update={"brevo_email_enabled": True})
    outcome = email_delivery.send_email(None, enabled, manager, row.id, email.id)
    assert outcome.status == "provider_accepted" and outcome.id == approved.delivery.id
    assert email_delivery.send_email(None, enabled, manager, row.id, email.id) == outcome
    wire.assert_called_once()
    approver.assert_called_with(email_session, row, email, approved.approval_id)
    payload = json.loads(wire.call_args.args[0].content)
    assert payload["to"] == [{"email": email.recipient}] and payload["textContent"] == email.body
    email_session.scalar.return_value = project.created_at + timedelta(minutes=1)
    delivered = email_delivery.reconcile_email(None, manager, row.id, email.id, email_delivery.Reconciliation(
        delivery_id=outcome.id, expected_status="provider_accepted", outcome="delivered", evidence="recipient_confirmation",
        confirm=True,
    ))
    assert delivered.status == "delivered" and delivered.accepted_at < delivered.delivered_at

    committed_status = CommunicationStatus(
        contract_revision_id=contract.id, project_id=project.id, recipient=email.recipient, drafting_available=True,
        slots=[], drafts=[email.model_copy(update={"decision": "approve"})], deliveries=[delivered], delivery_events=[],
        history_offset=0, has_more=False,
    )
    monkeypatch.setattr(integration, "request", AsyncMock(return_value=SimpleNamespace(content=committed_status.model_dump_json())))
    monkeypatch.setattr(integration, "_project", AsyncMock(return_value=project))
    monkeypatch.setattr(verify_m5, "_staffing_audit", Mock())
    monkeypatch.setattr(verify_m5, "_project_counts", lambda _: (
        2, len(records["projects"]), len(records["milestones"]), len(records["tasks"]), len(records["task_dependencies"]),
        len(records["task_assignments"]), len(records["capacity_reservations"]),
    ))
    events = ("initiation_created", "extraction_claimed", "extraction_completed", "contract_confirmed", "planning_claimed",
              "planning_published", "staffing_claimed", "staffed_proposal_saved", "proposal_approved", "project_created",
              "email_draft_saved", "email_approved", "email_dispatch_claimed", "email_provider_outcome", "email_delivery_reconciled")
    monkeypatch.setattr(integration.m4, "snapshot", lambda *_args, **_kwargs: {
        "revision": integration.BGE_SCHEMA,
        "counts": [10, 19, 19, 4, 5, integration.EXHAUSTED_INVENTORY[5] + len(events), 8, 32, 2],
    })
    db = Mock()
    db.execute.return_value.fetchall.return_value = [(event, "success", 1) for event in events]
    db.execute.return_value.fetchone.return_value = (1, 1, 1)
    receipts = {name: dict(groq_requests=requests, groq_completion_ceiling=cap)
                for name, requests, cap in (("fresh-extract", 1, 2560), ("plan", 2, 2816),
                                            ("allocate", 3, 3072), ("draft-email", 1, 512))}
    def offline_loop():
        # Windows initializes asyncio with a local socketpair. Restore the external network guard before the test runs.
        with monkeypatch.context() as initialization:
            initialization.setattr(socket.socket, "connect", no_network)
            return asyncio.new_event_loop()

    asyncio.run(integration._verify_final(None, db, "/synthetic", {
        "exhausted_parent_sha256": "synthetic", "initiation_id": str(row.id), "provider_debits": receipts,
        "planning_repairs": 0, "draft_id": str(email.id), "delivery_id": str(delivered.id),
    }, {}), loop_factory=offline_loop)
