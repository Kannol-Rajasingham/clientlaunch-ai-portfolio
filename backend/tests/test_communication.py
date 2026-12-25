from datetime import date, datetime, timezone
from io import StringIO
from json import dumps
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from app.api.communication import DecisionRequest, DraftRequest, SendRequest
from app.communication import Presentation, onboarding_report, render_email, run_communication_agent
from app.contract_analysis.clarification import ClarificationError, Reply, _derived, apply_reply, questions
from app.contract_analysis.review import Correction, ManagerDates, correct_snapshot, validate_review_snapshot
from app.contract_analysis.schemas import AnalysisSuccess, ClarificationEvidence, ManagerDateEvidence, ManagerInputsV1, SowEvidence, TrustedSourceV1
from app.contract_analysis.validation import ordered_issues, readiness, resolve_timing
from app.core.config import Settings
from app.db.communication_records import StoredPresentation
from app.db.contract_records import ContractError, RevisionSnapshot
from app.db.email_delivery import Reconciliation
from app.db.project_records import ProjectDetail, ProjectMilestone, ProjectTask
from app.main import create_app
from app.pdf_parser import parse_pdf
from backend.scripts.synthetic_sows import atlas_sow
from backend.tests.test_grounded_planning import confirmed_atlas  # noqa: F401


def atlas_missing_commencement(confirmed):
    facts = confirmed.facts.model_copy(deep=True)
    facts.manager_inputs.commencement = None
    facts.timeline = resolve_timing(facts.timeline, facts.dependencies, facts.manager_inputs)
    missing, contradictions = _derived(facts)
    facts.missing_information = ordered_issues(missing)
    facts.contradictions = ordered_issues(contradictions)
    facts.gates = readiness(missing, contradictions)
    evidence = confirmed.evidence.model_copy(update={
        "spans": [span for span in confirmed.evidence.spans if isinstance(span, SowEvidence)],
    })
    return AnalysisSuccess(facts=facts, evidence=evidence)


def test_client_reply_rechecks_atlas_dates_and_preserves_sow_evidence(confirmed_atlas):
    before = atlas_missing_commencement(confirmed_atlas)
    assert before.facts.gates.scheduling_blocked
    target = next(item for item in questions(before.facts) if "commencement" in item.resolutions)
    assert target.evidence_ids and target.issue.blocks == "scheduling"
    reply = Reply(source="recorded_client_reply", response="We confirm 2027-04-05 as commencement.",
                  resolution="commencement", value="2027-04-05", confirm=True)
    question_id, actor = uuid4(), uuid4()
    saved = apply_reply(before, target, reply, question_id, actor, datetime.now(timezone.utc))
    assert saved.facts.manager_inputs == confirmed_atlas.facts.manager_inputs
    assert saved.facts.timeline == confirmed_atlas.facts.timeline
    assert not saved.facts.gates.approval_blocked
    assert saved.evidence.spans[:-1] == before.evidence.spans
    evidence = saved.evidence.spans[-1]
    assert isinstance(evidence, ClarificationEvidence)
    assert (evidence.clarification_id, evidence.recorded_by, evidence.quotation, evidence.date_field) == (
        question_id, actor, reply.response, "commencement",
    )
    assert evidence.source == "recorded_client_reply"
    assert before.facts.manager_inputs.commencement is None
    assert AnalysisSuccess.model_validate_json(saved.model_dump_json()) == saved


def test_record_only_keeps_gates_and_rejects_unsupported_normalization(confirmed_atlas):
    before = atlas_missing_commencement(confirmed_atlas)
    target = next(item for item in questions(before.facts) if "commencement" in item.resolutions)
    args = (uuid4(), uuid4(), datetime.now(timezone.utc))
    reply = Reply(source="manager_input", response="The client has not confirmed a day.", confirm=True)
    assert apply_reply(before, target, reply, *args).facts == before.facts
    with pytest.raises(ClarificationError, match="clarification_value_unsupported"):
        apply_reply(before, target, reply.model_copy(update={"resolution": "commencement", "value": "2027-04-05"}), *args)
    with pytest.raises(ClarificationError, match="clarification_value_unsupported"):
        apply_reply(before, target, reply.model_copy(update={
            "resolution": "commencement", "value": "2027-99-05", "response": "2027-99-05",
        }), *args)
    with pytest.raises(ClarificationError, match="clarification_value_unsupported"):
        apply_reply(before, target, reply.model_copy(update={
            "resolution": "commencement", "value": "2027-04-05", "response": "The other date was 12027-04-05.",
        }), *args)
    with pytest.raises(ValidationError):
        Reply(source="recorded_client_reply", response="Reply", confirm=False)


def test_pdf_review_and_manager_dates_remain_available_after_clarification(confirmed_atlas):
    before = atlas_missing_commencement(confirmed_atlas)
    target = next(item for item in questions(before.facts) if "commencement" in item.resolutions)
    reply = Reply(source="recorded_client_reply", response="We confirm 2027-04-05.", resolution="commencement",
                  value="2027-04-05", confirm=True)
    amended = apply_reply(before, target, reply, uuid4(), uuid4(), datetime.now(timezone.utc))
    source = TrustedSourceV1(before.evidence.sow_version_id, parse_pdf(atlas_sow()), ManagerInputsV1(client_name="Atlas Logistics"))
    validate_review_snapshot(source, amended)
    updated = correct_snapshot(source, amended, Correction(manager_dates=ManagerDates(commencement="2027-04-06")),
                               uuid4(), uuid4())
    validate_review_snapshot(source, updated)
    assert updated.facts.manager_inputs.commencement.isoformat() == "2027-04-06"
    assert updated.evidence.spans[:-1] == amended.evidence.spans
    assert isinstance(updated.evidence.spans[-1], ManagerDateEvidence)


def test_communication_agent_bounds_model_claims_and_uses_only_grounded_question(confirmed_atlas):
    before = atlas_missing_commencement(confirmed_atlas)
    contract = RevisionSnapshot(uuid4(), 1, before.facts, before.evidence)
    question = next(item for item in questions(before.facts) if "commencement" in item.resolutions)
    model, refresh = Mock(), Mock()
    structured = model.bind.return_value
    structured.invoke.return_value = AIMessage(
        content=dumps({"tone": "formal", "detail": "summary", "first": "requirements"}),
        response_metadata={"finish_reason": "STOP"},
    )
    result = run_communication_agent(model, "clarification", None, contract, contact_name="Synthetic Contact",
                                     question=question, check_active=refresh)
    assert result["message"] == render_email("clarification", "Synthetic Contact", Presentation(
        tone="formal", first="requirements",
    ), question=question)
    assert question.question in result["message"].body
    assert refresh.call_count == 2
    structured.invoke.assert_called_once()
    assert all("Atlas" not in message.content for message in structured.invoke.call_args.args[0])
    structured.invoke.return_value.content = '{"unsupported_date": "2039-01-01"}'
    with pytest.raises(ContractError, match="communication_unavailable"):
        run_communication_agent(model, "clarification", None, contract, contact_name="Synthetic Contact",
                                question=question, check_active=refresh)


def test_new_atlas_email_separates_contract_terms_and_schedule_and_preserves_legacy(confirmed_atlas):
    contract = RevisionSnapshot(uuid4(), 1, confirmed_atlas.facts, confirmed_atlas.evidence)
    contractual = next(item for item in contract.facts.timeline if item.relation == "due" and item.resolved_date)
    end = date(2027, 4, 12)
    milestone = ProjectMilestone(id=uuid4(), local_key="1", title="Milestone A", due_date=end)
    task = ProjectTask(id=uuid4(), local_key="1", milestone_id=milestone.id, title="Audit dispatch data",
                       description=None, effort_minutes=480, planned_start=end, planned_end=end, requirements=[],
                       source_refs=[], employee_id=uuid4(), employee_name="Synthetic Engineer", prerequisites=[], reservations=[])
    project = ProjectDetail(id=uuid4(), initiation_id=uuid4(), proposal_revision_id=uuid4(), name="Synthetic Atlas",
                            start_date=date(2027, 4, 5), deadline=date(2027, 5, 17), created_at=datetime.now(timezone.utc),
                            milestones=[milestone], tasks=[task])
    old = StoredPresentation.model_validate({"tone": "formal", "detail": "detailed"})
    new = StoredPresentation.model_validate({"tone": "formal", "detail": "detailed", "format_version": 2})
    assert old.model_dump() == new.model_dump() == {"tone": "formal", "detail": "detailed", "first": "milestones"}
    report = onboarding_report(project, contract, new)
    legacy = render_email("kickoff", "Test Contact", old, report=report, contract=contract, organization_name="Nexora Technologies",
                          format_version=old.format_version)
    rendered = render_email("kickoff", "Test Contact", new, report=report, contract=contract, organization_name="Nexora Technologies",
                            format_version=new.format_version)
    assert legacy.body.endswith("Kind regards,") and "Scheduled assignments" in legacy.body
    assert rendered.body.endswith("Kind regards,\nNexora Technologies")
    terms, schedule = rendered.body.split("Scheduled delivery:")
    assert "Contractual dates and duration" in terms and contractual.resolved_date.isoformat() in terms
    assert f"Scheduled milestone completions\n- Milestone A — {end.isoformat()}" in schedule
    assert "See the approved onboarding report" not in rendered.body
    assert "Synthetic Engineer" in rendered.body
    with pytest.raises(ValidationError):
        DraftRequest.model_validate({"expected_revision_id": contract.id, "purpose": "kickoff",
                                     "selection": {"format_version": 1}})


@pytest.mark.parametrize(("reason", "text"), [
    ("MAX_TOKENS", '{"tone":"formal"}'),
    ("SAFETY", '{}'),
    ("STOP", '{"tone":"standard","tone":"formal"}'),
])
def test_communication_rejects_partial_refused_or_ambiguous_selection(confirmed_atlas, reason, text):
    contract = RevisionSnapshot(uuid4(), 1, confirmed_atlas.facts, confirmed_atlas.evidence)
    model, refresh = Mock(), Mock()
    model.bind.return_value.invoke.return_value = AIMessage(content=text, response_metadata={"finish_reason": reason})
    with pytest.raises(ContractError, match="communication_unavailable"):
        run_communication_agent(model, "kickoff", None, contract, check_active=refresh)
    refresh.assert_called_once_with()


def test_communication_routes_require_auth_and_allow_only_scoped_post_cors():
    app = create_app(Settings(_env_file=None))
    revision = uuid4()
    path = f"/api/v1/initiations/{revision}"
    with TestClient(app) as client:
        for route in ("/clarifications", "/communication", "/communication/drafts"):
            method = "POST" if route.endswith("drafts") else "GET"
            payload = {"json": {"expected_revision_id": str(revision), "purpose": "kickoff"}} if method == "POST" else {}
            assert client.request(method, path + route, **payload).status_code == 401
        allowed = client.options(f"{path}/clarifications/{revision}/reply", headers={
            "Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Authorization, Content-Type, Idempotency-Key",
        })
        assert allowed.status_code == 200
        denied = client.options(f"{path}/communication/not-a-command", headers={
            "Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST",
        })
        assert denied.status_code == 400


@pytest.mark.parametrize("value", [1, 1.0, "true", False])
def test_sensitive_communication_actions_require_a_literal_boolean(value):
    actions = [
        (Reply, {"source": "manager_input", "response": "An attributed response."}),
        (DecisionRequest, {"decision": "approve"}),
        (SendRequest, {}),
        (Reconciliation, {"delivery_id": uuid4(), "expected_status": "uncertain", "outcome": "delivered",
                          "evidence": "provider_activity"}),
    ]
    for model, fields in actions:
        with pytest.raises(ValidationError):
            model.model_validate({**fields, "confirm": value})
        assert model.model_validate({**fields, "confirm": True}).confirm is True


def test_m6_offline_sql_keeps_scoped_foreign_keys_and_narrow_runtime_grants():
    output = StringIO()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=output)
    command.upgrade(config, "c7d2916ae4f0:e31a9d4726bf", sql=True)
    sql = " ".join(output.getvalue().split())
    assert "REFERENCES clientlaunch.projects (organization_id, initiation_id, id)" in sql
    assert "REFERENCES clientlaunch.clarifications (organization_id, initiation_id, id, contract_revision_id)" in sql
    assert "REFERENCES clientlaunch.approvals (organization_id, initiation_id, id, email_draft_id, decision)" in sql
    for table, guard in (("clarifications", "guard_clarification_history"),
                         ("email_deliveries", "guard_email_delivery_history")):
        assert f"CREATE TRIGGER {guard} BEFORE UPDATE ON clientlaunch.{table}" in sql
        assert f"REVOKE EXECUTE ON FUNCTION clientlaunch.{guard}() FROM PUBLIC, clientlaunch_runtime" in sql
    grants = [statement.strip() for statement in sql.split(";") if statement.strip().startswith("GRANT ")]
    assert len(grants) == 6
    assert all("TO clientlaunch_runtime" in grant for grant in grants)
    assert {grant.rsplit(" ON ", 1)[-1].split()[0] for grant in grants} == {
        "clientlaunch.clarifications", "clientlaunch.email_drafts", "clientlaunch.email_deliveries", "clientlaunch.approvals",
    }
    assert not any("DELETE" in grant or "UPDATE ON" in grant or "WITH GRANT OPTION" in grant for grant in grants)
    output.seek(0)
    output.truncate()
    command.downgrade(config, "e31a9d4726bf:c7d2916ae4f0", sql=True)
    rollback = output.getvalue()
    assert rollback.index("IN ACCESS EXCLUSIVE MODE") < rollback.index("M6 history prevents downgrade")
    assert rollback.index("DROP TABLE clientlaunch.email_drafts") < rollback.index("DROP CONSTRAINT uq_projects_initiation_identity")
