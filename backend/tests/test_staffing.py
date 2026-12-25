"""Validated Atlas staffing and allocation regressions with no provider network."""

from datetime import date
from io import StringIO
from json import loads
from pathlib import Path
import socket
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx2
import httpx
import pytest
from alembic import command
from alembic.config import Config
from langchain_core.messages import AIMessage

from app.allocation import AllocationError, AllocationProviderError, CheckEmployeeAvailability, FindEmployees, propose_assignments
from app import allocation_processing
from app.core.config import Settings
from app.db.contract_records import ContractError
from app.db import staffing_records
from app.integrations.gemini import create_gemini_model
from app.planning import validate_plan
from app.scheduling import Assignment, Resource, daily_limit, project_window, schedule_plan
from backend.scripts.nexora_dataset import NEXORA
from backend.scripts import qualify_atlas_allocation as qualification
from backend.tests.test_grounded_planning import confirmed_atlas, indexed_corpus, sample_candidate  # noqa: F401


@pytest.fixture
def atlas_staffing(confirmed_atlas, indexed_corpus):
    facts = confirmed_atlas.facts
    candidate = sample_candidate(facts)
    candidate.tasks[2].skills = ["React"]
    plan, validation = validate_plan(facts, candidate, indexed_corpus, 1, 0)
    by_code = {item.code: Resource(uuid4(), item.name, frozenset(item.skills), item.weekly_minutes)
               for item in NEXORA.employees}
    staff = [by_code[code] for code in ("EMP-012", "EMP-001", "EMP-009")]
    resources = {item.id: item for item in staff}
    assignments = [Assignment(task=number, employee_id=item.id) for number, item in enumerate(staff, 1)]
    return facts, plan, validation, assignments, resources


def test_validated_atlas_schedule_keeps_contract_dates_and_exact_reservations(atlas_staffing):
    facts, plan, validation, assignments, resources = atlas_staffing
    first = assignments[0].employee_id
    booked = {(first, date(2027, 4, 5)): 480}
    schedule = schedule_plan(facts, plan, assignments, resources, booked)
    assert schedule.feasible and schedule.window.start == date(2027, 4, 5)
    assert validation.topological_order == [1, 2, 3]
    assert schedule.tasks[0].start == date(2027, 4, 6)
    assert all(left.end < right.start for left, right in zip(schedule.tasks, schedule.tasks[1:]))
    assert all(item.end <= deadline for item, deadline in zip(schedule.tasks, (
        date(2027, 4, 16), date(2027, 4, 30), date(2027, 5, 14),
    )))
    assert all(sum(day.minutes for day in task.reservations) == 480 for task in schedule.tasks)
    assert schedule_plan(facts, plan, assignments, resources, {}, approved=schedule) == schedule
    conflict = booked | {(first, schedule.tasks[0].start): 1}
    assert not schedule_plan(facts, plan, assignments, resources, conflict, approved=schedule).feasible


def test_missing_skills_cycles_and_deadline_failures_remain_explicit(atlas_staffing):
    facts, plan, _, assignments, resources = atlas_staffing
    outsider = Assignment(task=1, employee_id=uuid4())
    result = schedule_plan(facts, plan, [outsider, *assignments[1:]], resources, {})
    assert {issue.code for issue in result.issues} == {"employee_unavailable", "prerequisite_unresolved"}
    wrong_skill = Assignment(task=1, employee_id=assignments[-1].employee_id)
    assert schedule_plan(facts, plan, [wrong_skill, *assignments[1:]], resources, {}).issues[0].code == "skill_gap"
    cycle = plan.model_copy(deep=True)
    cycle.tasks[0].prerequisites = [3]
    assert schedule_plan(facts, cycle, assignments, resources, {}).issues[0].code == "invalid_dependency_graph"
    bounded = facts.model_copy(deep=True)
    bounded.manager_inputs.deadline = date(2027, 4, 5)
    result = schedule_plan(bounded, plan, assignments, resources, {})
    assert not result.feasible
    assert any(issue.code == "insufficient_capacity_before_deadline" for issue in result.issues)
    assert daily_limit(2002, date(2027, 4, 5)) == 401 and daily_limit(2002, date(2027, 4, 10)) == 0
    required = facts.model_copy(deep=True)
    required.facts.append(facts.facts[0].model_copy(update={
        "kind": "explicit_skills", "state": "stated", "modality": "required", "value": "Unmapped specialty",
    }))
    assert schedule_plan(required, plan, assignments, resources, {}).issues[0].code == "contract_skill_unmapped"


def test_fixed_finish_remains_a_gate_when_greedy_schedule_would_finish_early(atlas_staffing):
    facts, plan, _, assignments, resources = atlas_staffing
    scheduled = schedule_plan(facts, plan, assignments, resources, {})
    assert scheduled.feasible
    project_finish = scheduled.tasks[-1].end
    new_facts = facts.model_copy(deep=True)
    fixed = next(item for item in new_facts.timeline if item.relation == "due").model_copy(update={
        "target_id": None, "relation": "finish", "resolved_date": date(2027, 5, 14),
    })
    new_facts.timeline.append(fixed)
    new_plan = plan.model_copy(update={"timeline": new_facts.timeline})
    result = schedule_plan(new_facts, new_plan, assignments, resources, {})
    assert result.tasks[-1].end == project_finish and not result.feasible
    assert result.issues[0].code == "contract_fixed_date_mismatch"
    assert not schedule_plan(new_facts, new_plan, assignments, resources, {}, approved=scheduled).feasible


@pytest.fixture
def atlas_partial_allocation(atlas_staffing, monkeypatch):
    facts, plan, _, _, _ = atlas_staffing
    skills = ["data-engineering", "machine-learning", "business-analysis", "ui-ux-design", "data-engineering"]
    tasks = [plan.tasks[0].model_copy(update={"skills": [skill], "prerequisites": [number - 1] if number > 1 else []})
             for number, skill in enumerate(skills, 1)]
    draft = plan.model_copy(update={"tasks": tasks})
    source = SimpleNamespace(contract=SimpleNamespace(facts=facts), base=SimpleNamespace(draft=draft))
    staff = {skill: Resource(uuid4(), skill, frozenset({skill}), 2400) for skill in dict.fromkeys(skills)}
    row, session = SimpleNamespace(organization_id=uuid4()), object()
    book = Mock(return_value={})

    def directory(scope_session, org, *, skills, limit):
        assert scope_session is session and org == row.organization_id and limit > 1
        return {resource.id: resource for resource in staff.values() if set(skills) <= resource.skills}

    monkeypatch.setattr(staffing_records, "resource_directory", directory)
    monkeypatch.setattr(staffing_records, "committed_minutes", book)
    preferences = [Assignment(task=number, employee_id=staff["data-engineering"].id) for number in (1, 5)]
    return session, row, source, staff, book, preferences


def test_atlas_recovers_three_omitted_tasks_with_scoped_roster_and_capacity(atlas_partial_allocation):
    session, row, source, staff, book, preferences = atlas_partial_allocation
    preferred = staff["data-engineering"]
    start = project_window(source.contract.facts).start
    book.return_value = {(preferred.id, start): 480}
    result = staffing_records._automatic_schedule(session, row, source, preferences)
    assert result.feasible and [item.task for item in result.tasks] == [1, 2, 3, 4, 5]
    assert [item.employee_id for item in result.tasks] == [
        staff[skill].id for skill in ("data-engineering", "machine-learning", "business-analysis", "ui-ux-design", "data-engineering")
    ]
    assert start < result.tasks[0].start and all(a.end < b.start for a, b in zip(result.tasks, result.tasks[1:]))
    assert all(sum(day.minutes for day in item.reservations) == 480 for item in result.tasks)
    assert set(book.call_args.args[2]) == {resource.id for resource in staff.values()}


def test_atlas_reports_missing_skills_capacity_and_dependencies(atlas_partial_allocation):
    session, row, source, staff, _, preferences = atlas_partial_allocation
    staff["machine-learning"] = Resource(uuid4(), "Unavailable", frozenset({"machine-learning"}), 0)
    del staff["business-analysis"]
    source.base.draft.tasks[2].prerequisites = []
    result = staffing_records._automatic_schedule(session, row, source, preferences)
    assert [item.task for item in result.tasks] == [1]
    assert {issue.task: issue.code for issue in result.issues} == {
        2: "insufficient_capacity_before_deadline", 3: "no_active_skill_match",
        4: "prerequisite_unresolved", 5: "prerequisite_unresolved",
    }


def test_atlas_bounded_repair_chooses_earlier_finish_to_unblock_dependents(atlas_partial_allocation):
    session, row, source, staff, _, _ = atlas_partial_allocation
    slow = Resource(uuid4(), "Slow", frozenset({"data-engineering"}), 300)
    staff["slow"] = slow
    result = staffing_records._automatic_schedule(session, row, source, [Assignment(task=1, employee_id=slow.id)])
    assert result.feasible and len(result.tasks) == 5 and result.tasks[0].employee_id == staff["data-engineering"].id


def test_isolated_atlas_qualification_bounds_wire_budget_and_fences_second_attempt(atlas_partial_allocation, tmp_path, monkeypatch):
    _, _, source, staff, _, preferences = atlas_partial_allocation
    facts = source.contract.facts
    window = project_window(facts)
    employee = str(preferences[0].employee_id)
    snapshot = qualification.AtlasSnapshot(facts, source.base.draft, window, {item.id: item for item in staff.values()}, {})
    settings = Settings(_env_file=None, generation_provider="groq", groq_api_key="fixture-groq-key")
    wire_caps = []
    replies = iter([
        {"searches": [{"skills": ["data-engineering"]}]},
        {"employee_ids": [employee], "start": str(window.start), "end": str(window.start)},
        {"assignments": [item.model_dump(mode="json") for item in preferences]},
    ])

    def respond(request):
        from json import dumps

        wire_caps.append(loads(request.content)["max_completion_tokens"])
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": dumps(next(replies))}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        })

    class InterceptedTransport(httpx.MockTransport):
        def __init__(self, **_):
            super().__init__(respond)

    monkeypatch.setattr(httpx, "HTTPTransport", InterceptedTransport)
    monkeypatch.setattr(socket.socket, "connect", lambda *_: pytest.fail("Qualification test attempted a network request."))
    monkeypatch.setattr(qualification, "REPO", tmp_path)
    monkeypatch.setattr(qualification, "_git", Mock(return_value="a" * 40))
    path = tmp_path / "atlas-allocation-qualification.json"
    assert qualification._qualify(snapshot, settings, path)
    raw = path.read_text(encoding="utf-8")
    result = loads(raw)
    assert wire_caps == [768, 768, 1536] and result["phase"] == "passed"
    assert result["model_preferences"] == 2 and result["scheduled"] == 5 and result["issues"] == []
    assert result["provider_debits"]["allocate"]["groq_completion_ceiling"] == 3072
    assert employee not in raw and "fixture-groq-key" not in raw
    with pytest.raises(qualification.ManagerError, match="receipt already exists"):
        qualification._qualify(snapshot, settings, path)
    assert wire_caps == [768, 768, 1536]


@pytest.mark.parametrize(("remaining", "scenario"), [(480, "success"), (0, "capacity"), (480, "duplicate"), (480, "provider")])
def test_allocation_uses_intercepted_real_wire_and_scoped_tool_results(atlas_staffing, monkeypatch, remaining, scenario):
    facts, plan, _, assignments, _ = atlas_staffing
    window = project_window(facts)
    assert window is not None
    employee = assignments[0].employee_id
    requests = []

    def no_network(*_args, **_kwargs):
        pytest.fail("allocation test attempted network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.delenv("GOOGLE_GENAI_HTTP_CLIENT", raising=False)
    model = create_gemini_model(Settings(_env_file=None, gemini_model="gemini-3.8-flash",
                                         gemini_api_key="synthetic-staffing-only"), allow_redirects=False)

    def intercept(request):
        payload = loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            part = {"functionCall": {"name": FindEmployees.__name__, "args": {"skills": ["Data Engineering"]}}}
        elif len(requests) == 2:
            assert str(employee) in str(payload["contents"])
            if scenario == "provider":
                return httpx2.Response(503, json={"error": {"code": 503, "status": "UNAVAILABLE",
                                                            "message": "synthetic private detail"}})
            part = {"functionCall": {"name": CheckEmployeeAvailability.__name__, "args": {
                "employee_ids": [str(employee)], "start": window.start.isoformat(), "end": window.start.isoformat(),
            }}}
        else:
            assert "remaining_minutes_by_workday" in str(payload["contents"])
            assert payload["generationConfig"]["responseMimeType"] == "application/json"
            part = {"text": '{"assignments": [{"task": 1, "employee_id": "' + str(employee) + '"}]}'}
            if scenario == "duplicate":
                part["text"] = part["text"].replace('"task": 1', '"task": 2, "task": 1')
        return httpx2.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP"}]})

    transport = httpx2.MockTransport(intercept)
    monkeypatch.setattr(model.client._api_client._httpx_client, "_transport_for_url", lambda _url: transport)
    find = Mock(return_value=[{"id": str(employee), "skills": ["data-engineering"]}])
    capacity = Mock(return_value=[{"id": str(employee), "remaining_minutes_by_workday": [remaining]}])
    if scenario == "success":
        assert propose_assignments(plan, window, model, find, capacity, lambda: None) == assignments[:1]
    elif scenario == "provider":
        with pytest.raises(AllocationProviderError, match="allocation_unavailable") as failure:
            propose_assignments(plan, window, model, find, capacity, lambda: None)
        assert failure.value.details == {
            "phase": "availability", "category": "server_error", "exception_class": "GoogleAPIError",
            "http_status": 503, "provider_status": "UNAVAILABLE",
        }
        assert len(requests) == 2
        capacity.assert_not_called()
        return
    else:
        with pytest.raises(AllocationError, match="allocation_invalid_output"):
            propose_assignments(plan, window, model, find, capacity, lambda: None)
    assert len(requests) == 3
    find.assert_called_once_with(["data-engineering"])
    assert capacity.call_args.args[0] == [employee]


@pytest.mark.parametrize("directory_reason", ["STOP", "MAX_TOKENS"])
def test_agent_cannot_query_an_employee_outside_its_directory_results(atlas_staffing, directory_reason):
    facts, plan, _, assignments, _ = atlas_staffing
    window = project_window(facts)
    assert window is not None
    model = Mock()
    bindings = model.bind_tools.return_value.invoke
    bindings.side_effect = [
        AIMessage(content="", tool_calls=[{"name": "FindEmployees", "args": {"skills": []}, "id": "directory"}],
                  response_metadata={"finish_reason": directory_reason}),
        AIMessage(content="", tool_calls=[{"name": "CheckEmployeeAvailability", "args": {
            "employee_ids": [str(uuid4())], "start": window.start.isoformat(), "end": window.start.isoformat(),
        }, "id": "capacity"}], response_metadata={"finish_reason": "STOP"}),
    ]
    capacity = Mock()
    directory = Mock(return_value=[{"id": str(assignments[0].employee_id)}])
    with pytest.raises(AllocationError, match="allocation_invalid_tool"):
        propose_assignments(plan, window, model, directory, capacity, lambda: None)
    assert directory.call_count == int(directory_reason == "STOP")
    capacity.assert_not_called()
    model.bind.assert_not_called()


def test_exhausted_claim_reconciliation_requires_no_provider_configuration(monkeypatch):
    engine = Mock()
    enter_claim = Mock(side_effect=ContractError("staffing_attempts_exhausted"))
    model = Mock()
    monkeypatch.setattr(allocation_processing, "create_execution_engine", lambda _: engine)
    monkeypatch.setattr(allocation_processing, "claim_staffing", enter_claim)
    monkeypatch.setattr(allocation_processing.from_thread, "run", Mock())
    monkeypatch.setattr(allocation_processing, "create_gemini_model", model)
    abandoned = uuid4()
    with pytest.raises(ContractError, match="staffing_attempts_exhausted"):
        allocation_processing.execute_allocation(
            Settings(_env_file=None, allocation_model=None, gemini_api_key=None),
            Mock(), Mock(), uuid4(), uuid4(), 2, abandoned, Mock(),
        )
    assert enter_claim.call_args.kwargs["recovery"] == abandoned
    model.assert_not_called()
    engine.dispose.assert_called_once()


def test_candidate_sql_limits_runtime_permissions_and_exact_approval(monkeypatch):
    def no_connection(*_args, **_kwargs):
        pytest.fail("offline staffing migration attempted a connection")

    output = StringIO()
    monkeypatch.setattr("psycopg.connect", no_connection)
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=output)
    command.upgrade(config, "b8e4c2a671d0:c7d2916ae4f0", sql=True)
    sql = output.getvalue()
    assert "REFERENCES clientlaunch.approvals (organization_id, initiation_id, id, proposal_revision_id, decision)" in sql
    assert "REFERENCES clientlaunch.task_assignments (organization_id, id, employee_id)" in sql
    assert "GRANT UPDATE (capacity_lock_guard) ON TABLE clientlaunch.employees TO clientlaunch_runtime" in sql
    assert "capacity_lock_guard boolean NOT NULL DEFAULT true" in sql
    assert "CHECK (capacity_lock_guard)" in sql
    assert "GRANT UPDATE (weekly_capacity_minutes)" not in sql
    grants = [line for line in sql.splitlines() if line.startswith("GRANT ")]
    assert len(grants) == 15 and all(line.endswith(" TO clientlaunch_runtime;") for line in grants)
    assert all("clientlaunch." in line and "DELETE" not in line for line in grants)
    assert "GRANT USAGE" not in sql and "CREATE EXTENSION" not in sql
