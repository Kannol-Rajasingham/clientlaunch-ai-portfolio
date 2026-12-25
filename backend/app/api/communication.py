"""Manager-only clarification, onboarding and exact email endpoints."""

from typing import Annotated
from uuid import UUID

from anyio import from_thread
from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app.api.initiations import InitiationRoute, Manager, _database, _reverify_subject
from app.api.request_keys import idempotency_key
from app.communication import (
    OnboardingReport, Presentation, Purpose, communication_provider_failure, onboarding_report, run_communication_agent,
)
from app.contract_analysis.clarification import Reply
from app.contract_analysis.schemas import ExplicitConfirmation
from app.db.clarification_records import ClarificationStatus, SavedQuestion, clarification_status, record_reply, save_question
from app.db.communication_records import (
    CommunicationStatus, Decision, EmailDelivery, EmailDraft, communication_status, get_draft_source, get_report_source, save_draft,
)
from app.db.contract_records import ContractError
from app.db.email_delivery import EmailDecision, Reconciliation, decide_email, reconcile_email, send_email
from app.integrations.gemini import create_gemini_model
from app.integrations.generation import create_generation_model, generation_available

router = APIRouter(route_class=InitiationRoute, tags=["Clarification and communication"])


class ExactContract(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    expected_revision_id: UUID


class QuestionRequest(ExactContract):
    question_key: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class ReplyRequest(ExactContract):
    reply: Reply
    correct: bool = False


class DraftRequest(ExactContract):
    purpose: Purpose
    clarification_id: UUID | None = None
    expected_draft_id: UUID | None = None
    selection: Presentation | None = None


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Decision
    confirm: ExplicitConfirmation


class SendRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: ExplicitConfirmation


def _model_available(settings) -> bool:
    return generation_available(settings, settings.communication_model)


async def _agent(request: Request, manager: Manager, purpose, project, contract, *, contact_name=None, question=None,
                 organization_name=None):
    settings = request.app.state.settings
    if not _model_available(settings):
        raise ContractError("communication_unavailable")

    async def refresh():
        if await request.is_disconnected():
            raise ContractError("execution_interrupted")
        await _reverify_subject(request, manager)

    def run():
        runner = request.app.state.contract_runner
        if not runner.acquire(blocking=False):
            raise ContractError("execution_busy")
        try:
            try:
                model = create_generation_model(settings, settings.communication_model, 30, create_gemini_model)
            except Exception as error:
                raise communication_provider_failure(error, "configuration") from None
            return run_communication_agent(model, purpose, project, contract, contact_name=contact_name, question=question,
                                           organization_name=organization_name,
                                           check_active=lambda: from_thread.run(refresh))
        finally:
            runner.release()

    return await run_in_threadpool(run)


@router.get("/initiations/{initiation_id}/clarifications")
def get_clarifications(request: Request, manager: Manager, initiation_id: UUID) -> ClarificationStatus:
    return clarification_status(_database(request).engine, manager, initiation_id)


@router.post("/initiations/{initiation_id}/clarifications/questions")
def open_question(request: Request, manager: Manager, initiation_id: UUID, body: QuestionRequest) -> SavedQuestion:
    return save_question(_database(request).engine, manager, initiation_id, body.expected_revision_id, body.question_key)


@router.post("/initiations/{initiation_id}/clarifications/{question_id}/reply")
def add_reply(request: Request, manager: Manager, initiation_id: UUID, question_id: UUID, body: ReplyRequest) -> SavedQuestion:
    key = idempotency_key(request.headers)
    if key is None:
        raise ContractError("initiation_key_required")
    return record_reply(_database(request).engine, manager, initiation_id, body.expected_revision_id, question_id,
                        body.reply, key, correct=body.correct)


@router.get("/initiations/{initiation_id}/communication")
def get_communication(request: Request, manager: Manager, initiation_id: UUID,
                      offset: Annotated[int, Query(ge=0, le=10_000)] = 0) -> CommunicationStatus:
    return communication_status(_database(request).engine, manager, initiation_id, offset=offset,
                                can_generate=_model_available(request.app.state.settings))


@router.get("/projects/{project_id}/onboarding-report")
def get_report(request: Request, manager: Manager, project_id: UUID) -> OnboardingReport:
    project, contract = get_report_source(_database(request).engine, manager, project_id)
    return onboarding_report(project, contract, Presentation())


@router.post("/projects/{project_id}/onboarding-report")
async def generate_report(request: Request, manager: Manager, project_id: UUID, body: ExactContract) -> OnboardingReport:
    engine = _database(request).engine
    source = await run_in_threadpool(get_report_source, engine, manager, project_id)
    project, contract = source
    if body.expected_revision_id != contract.id:
        raise ContractError("revision_changed")
    result = await _agent(request, manager, "kickoff", project, contract)
    if await run_in_threadpool(get_report_source, engine, manager, project_id) != source:
        raise ContractError("source_snapshot_mismatch")
    return result["report"]


@router.post("/initiations/{initiation_id}/communication/drafts")
async def create_draft(request: Request, manager: Manager, initiation_id: UUID, body: DraftRequest) -> EmailDraft:
    engine = _database(request).engine
    inputs = (engine, manager, initiation_id, body.expected_revision_id, body.purpose,
              body.clarification_id, body.expected_draft_id)
    if body.selection is not None:
        return await run_in_threadpool(save_draft, *inputs, body.selection)
    source = await run_in_threadpool(get_draft_source, *inputs)
    generated = await _agent(request, manager, body.purpose, source.project, source.contract,
                             contact_name=source.contact[0], question=source.question.question if source.question else None,
                             organization_name=source.organization_name)
    return await run_in_threadpool(save_draft, *inputs, generated["selection"], reviewed_source=source)


@router.post("/initiations/{initiation_id}/communication/drafts/{draft_id}/decision")
def review_email(request: Request, manager: Manager, initiation_id: UUID, draft_id: UUID,
                 body: DecisionRequest) -> EmailDecision:
    return decide_email(_database(request).engine, request.app.state.settings, manager, initiation_id, draft_id, body.decision)


@router.post("/initiations/{initiation_id}/communication/drafts/{draft_id}/send")
async def dispatch_email(request: Request, manager: Manager, initiation_id: UUID, draft_id: UUID,
                         _body: SendRequest) -> EmailDelivery:
    await _reverify_subject(request, manager)
    return await run_in_threadpool(send_email, _database(request).engine, request.app.state.settings,
                                   manager, initiation_id, draft_id)


@router.post("/initiations/{initiation_id}/communication/drafts/{draft_id}/reconcile")
def reconcile(request: Request, manager: Manager, initiation_id: UUID, draft_id: UUID,
              body: Reconciliation) -> EmailDelivery:
    return reconcile_email(_database(request).engine, manager, initiation_id, draft_id, body)
