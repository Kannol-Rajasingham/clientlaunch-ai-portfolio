import asyncio
import re
from collections.abc import Awaitable, Callable
from datetime import date, datetime
from threading import Event
from typing import Annotated, Literal
from uuid import UUID

from anyio import from_thread
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, UUID4, field_validator
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from app.api.authentication import require_authenticated_identity
from app.api.authorization import require_manager_context
from app.api.request_keys import idempotency_key
from app.contract_analysis.review import Correction
from app.contract_analysis.schemas import ContractEvidenceV1, ContractFactsV1
from app.contract_processing import execute_contract, parse_contract_source
from app.db.authorization import ManagerContext
from app.db.business_queries import Page, Pagination
from app.db.contract_execution import MAX_EXTRACTION_ATTEMPTS, SAFE_FAILURES
from app.db.contract_records import ContractError, ContractRecords
from app.db.contract_review import ReviewCommand, ReviewResult, execute_review
from app.db.planning_records import MAX_PLANNING_ATTEMPTS, PlanningStatus, planning_status
from app.db.session import RuntimeDatabase
from app.integrations.database import DatabaseConfigurationError
from app.integrations.generation import generation_available
from app.planning_processing import execute_planning

_NO_STORE = {"Cache-Control": "no-store"}
_MAX_BODY_BYTES = 4096
_MAX_CORRECTION_BYTES = 16_384
_BODY_TIMEOUT = 5
_NOT_FOUND = {"initiation_not_found", "revision_not_found", "client_not_found", "sow_not_eligible",
              "project_not_found", "proposal_not_found", "clarification_not_found", "email_draft_not_found"}
_CONFLICT = {
    "idempotency_conflict", "execution_busy", "execution_recovery_required", "stale_execution_claim",
    "extraction_not_ready", "attempt_changed", "extraction_attempts_exhausted",
    "source_snapshot_mismatch", "source_integrity_failed", "execution_interrupted",
    "revision_changed", "contract_review_not_ready",
    "planning_not_ready", "planning_blocked", "planning_attempts_exhausted", "planning_insufficient_knowledge",
    "staffing_not_ready", "staffing_attempts_exhausted", "proposal_changed", "proposal_evidence_changed",
    "approval_blocked", "capacity_conflict",
    "clarification_not_ready", "clarification_changed", "communication_not_ready", "email_draft_changed",
    "email_already_claimed", "email_not_approved", "email_delivery_changed",
}
_UNAVAILABLE = {
    "database_unavailable", "execution_session_lost", "source_unavailable", "model_unavailable",
    "model_configuration", "execution_failed", "parser_busy", "worker_failed", "planning_unavailable", "allocation_unavailable",
    "communication_unavailable", "email_configuration", "planning_retrieval_unavailable",
}
_TIMED_OUT = {"model_timeout", "parser_timeout"}
Manager = Annotated[ManagerContext, Depends(require_manager_context)]


def _error(code: str, status: int, *, location: str | None = None) -> JSONResponse:
    headers = dict(_NO_STORE)
    if location:
        headers["Location"] = location
    return JSONResponse({"detail": {"code": code}}, status_code=status, headers=headers)


def _bounded_request(request: Request, max_bytes: int) -> Request:
    receive = request.receive
    size = 0
    complete = False
    deadline = asyncio.get_running_loop().time() + _BODY_TIMEOUT

    async def read():
        nonlocal size, complete
        if complete:
            return await receive()
        try:
            async with asyncio.timeout_at(deadline):
                message = await receive()
        except TimeoutError:
            raise HTTPException(408, {"code": "request_body_timeout"}) from None
        if message["type"] == "http.request":
            size += len(message.get("body", b""))
            if size > max_bytes:
                raise HTTPException(413, {"code": "request_too_large"})
            complete = not message.get("more_body", False)
        return message

    return Request(request.scope, read)


class InitiationRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handle = super().get_route_handler()
        max_bytes = _MAX_CORRECTION_BYTES if self.path.endswith(("/revisions", "/reply")) else _MAX_BODY_BYTES

        async def route(request: Request) -> Response:
            try:
                response = await handle(_bounded_request(request, max_bytes) if request.method == "POST" else request)
            except ContractError as error:
                code = error.code
                if code in _NOT_FOUND:
                    return _error("not_found", 404)
                if code in _CONFLICT:
                    identity = request.path_params.get("initiation_id")
                    return _error(code, 409, location=f"/api/v1/initiations/{UUID(identity)}" if identity else None)
                if code in _UNAVAILABLE:
                    return _error(code, 503)
                if code in _TIMED_OUT:
                    return _error(code, 504)
                if code == "application_access_denied":
                    return _error(code, 403)
                if code == "initiation_key_required":
                    return _error(code, 400)
                return _error(code, 422) if code in SAFE_FAILURES | {
                    "invalid_initiation_input", "invalid_manager_inputs", "invalid_snapshot",
                    "invalid_fact_edit", "ambiguous_fact_edit", "invalid_project_duration", "no_contract_change", "unresolved_contract_issue",
                    "invalid_staffing_assignment",
                    "clarification_value_unsupported", "email_contact_unavailable", "email_recipient_blocked",
                    "email_reconciliation_invalid",
                } else _error("execution_failed", 500)
            except RequestValidationError:
                return _error("invalid_request", 422)
            except DatabaseConfigurationError:
                return _error("database_unavailable", 503)
            except HTTPException as error:
                error.headers = {**(error.headers or {}), **_NO_STORE}
                raise
            except Exception:
                return _error("execution_failed", 500)
            response.headers.update(_NO_STORE)
            return response

        return route


class CreateInitiation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_id: UUID
    sow_version_id: UUID
    requested_start: date | None = None
    requested_deadline: date | None = None

    @field_validator("requested_start", "requested_deadline", mode="before")
    @classmethod
    def calendar_date(cls, value: object) -> date | None:
        if value is None:
            return None
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            raise ValueError("Use a calendar date in YYYY-MM-DD format.")
        return date.fromisoformat(value)


class StartInitiation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_attempt: int = Field(strict=True, ge=0, le=MAX_EXTRACTION_ATTEMPTS)


class RetryInitiation(StartInitiation):
    abandoned_advance_id: UUID4 | None = None


class InitiationStatus(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    client_id: UUID
    sow_version_id: UUID
    requested_start: date | None
    requested_deadline: date | None
    workflow_status: Literal["draft", "ready", "running", "waiting", "failed", "rejected", "cancelled", "completed"]
    stage: Literal["contract", "clarification", "planning", "staffing", "validation", "proposal_review",
                   "project_commit", "communication", "done"]
    pending_action: Literal["contract_review", "clarification", "proposal_review", "email_review"] | None
    advance_attempts: int
    advance_id: UUID | None
    advance_started_at: datetime | None
    last_error_code: str | None
    created_at: datetime
    updated_at: datetime

    @field_validator("last_error_code")
    @classmethod
    def sanitize_error(cls, code: str | None) -> str | None:
        return code if code is None or code in SAFE_FAILURES | {"extraction_attempts_exhausted"} else "execution_failed"


class InitiationDetail(InitiationStatus):
    current_revision_id: UUID | None = None


class RevisionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    revision_no: int
    facts: ContractFactsV1
    evidence: ContractEvidenceV1


class RevisionSummary(BaseModel):
    id: UUID
    revision_no: int
    source: Literal["extraction", "clarification", "manager_edit"]
    created_at: datetime


class ExpectedRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision_id: UUID


class CorrectRevision(ExpectedRevision):
    correction: Correction


class ConfirmRevision(ExpectedRevision):
    confirm: Literal[True]

    @field_validator("confirm", mode="before")
    @classmethod
    def require_confirmation(cls, value: object) -> bool:
        if value is not True:
            raise ValueError("Set confirm to true.")
        return True


class ReviewResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    revision_id: UUID
    revision_no: int
    workflow_status: Literal["waiting", "ready"]
    stage: Literal["contract", "clarification", "planning"]
    pending_action: Literal["contract_review", "clarification"] | None


_KEY_HEADER = {"parameters": [{"in": "header", "name": "Idempotency-Key", "required": True,
                               "schema": {"type": "string", "format": "uuid"}}]}
router = APIRouter(prefix="/initiations", tags=["initiations"], route_class=InitiationRoute)


def _database(request: Request) -> RuntimeDatabase:
    database = getattr(request.app.state, "runtime_database", None)
    if not isinstance(database, RuntimeDatabase):
        raise ContractError("database_unavailable")
    return database


def _records(request: Request, manager: ManagerContext) -> ContractRecords:
    return ContractRecords(_database(request).engine, manager)


@router.post("", status_code=201, responses={200: {"description": "Exact idempotent replay"}}, openapi_extra=_KEY_HEADER)
def create_initiation(request: Request, response: Response, manager: Manager, body: CreateInitiation) -> InitiationStatus:
    key = idempotency_key(request.headers)
    if key is None:
        raise ContractError("initiation_key_required")
    row, created = _records(request, manager).create_with_status(key, **body.model_dump())
    response.status_code = 201 if created else 200
    response.headers["Location"] = f"/api/v1/initiations/{row.id}"
    return InitiationStatus.model_validate(row)


@router.get("")
def list_initiations(request: Request, manager: Manager, page: Annotated[Pagination, Query()]) -> Page[InitiationStatus]:
    rows, more = _records(request, manager).list(page.limit, page.offset)
    return Page[InitiationStatus](items=[InitiationStatus.model_validate(row) for row in rows],
                                  **page.model_dump(), has_more=more)


@router.get("/{initiation_id}")
def initiation_detail(request: Request, manager: Manager, initiation_id: UUID) -> InitiationDetail:
    row, latest = _records(request, manager).get_status(initiation_id)
    return InitiationDetail.model_validate(row).model_copy(update={"current_revision_id": latest})


@router.get("/{initiation_id}/revisions")
def list_revisions(request: Request, manager: Manager, initiation_id: UUID,
                   page: Annotated[Pagination, Query()]) -> Page[RevisionSummary]:
    rows, more = _records(request, manager).list_revisions(initiation_id, page.limit, page.offset)
    return Page[RevisionSummary](items=[RevisionSummary(id=identity, revision_no=number, source=source, created_at=created)
                                       for identity, number, source, created in rows],
                                 **page.model_dump(), has_more=more)


@router.get("/{initiation_id}/revisions/{revision_id}")
def get_revision(request: Request, manager: Manager, initiation_id: UUID, revision_id: UUID) -> RevisionResponse:
    revision = _records(request, manager).get_revision(initiation_id, revision_id)
    if revision is None:
        raise ContractError("revision_not_found")
    return RevisionResponse.model_validate(revision)


async def _review(
    request: Request, manager: ManagerContext, identity: UUID, expected: UUID, correction: Correction | None = None,
) -> ReviewResult:
    key = idempotency_key(request.headers)
    if key is None:
        raise ContractError("initiation_key_required")
    command = ReviewCommand(expected, key, correction)
    interrupted = Event()

    async def refresh() -> None:
        if interrupted.is_set() or await request.is_disconnected():
            raise ContractError("execution_interrupted")
        await _reverify_subject(request, manager)
        if interrupted.is_set() or await request.is_disconnected():
            raise ContractError("execution_interrupted")

    def work() -> ReviewResult:
        return execute_review(_database(request).engine, manager, identity, command,
                              lambda source: parse_contract_source(request.app.state.settings, source),
                              lambda: from_thread.run(refresh))

    try:
        return await run_in_threadpool(work)
    except asyncio.CancelledError:
        interrupted.set()
        raise


@router.post("/{initiation_id}/revisions", status_code=201,
             responses={200: {"description": "Exact idempotent replay"}}, openapi_extra=_KEY_HEADER)
async def correct_revision(
    request: Request, response: Response, manager: Manager, initiation_id: UUID, body: CorrectRevision,
) -> ReviewResponse:
    result = await _review(request, manager, initiation_id, body.expected_revision_id, body.correction)
    response.status_code = 200 if result.replay else 201
    response.headers["Location"] = f"/api/v1/initiations/{initiation_id}/revisions/{result.revision_id}"
    return ReviewResponse.model_validate(result)


@router.post("/{initiation_id}/review", openapi_extra=_KEY_HEADER)
async def confirm_revision(
    request: Request, response: Response, manager: Manager, initiation_id: UUID, body: ConfirmRevision,
) -> ReviewResponse:
    result = await _review(request, manager, initiation_id, body.expected_revision_id)
    response.headers["Location"] = f"/api/v1/initiations/{initiation_id}"
    return ReviewResponse.model_validate(result)


async def _reverify_subject(request: Request, manager: ManagerContext) -> None:
    fresh = await require_authenticated_identity(request)
    if fresh.auth_user_id != manager.auth_user_id:
        raise HTTPException(401, "Invalid or missing bearer credentials.", headers={"WWW-Authenticate": "Bearer"})


async def _advance(request: Request, manager: ManagerContext, identity: UUID, *, operation: Literal["start", "retry"],
                   expected_attempt: int, abandoned_advance_id: UUID | None = None) -> InitiationDetail:
    interrupted = Event()

    async def reverify() -> None:
        if interrupted.is_set() or await request.is_disconnected():
            raise ContractError("execution_interrupted")
        await _reverify_subject(request, manager)
        if interrupted.is_set() or await request.is_disconnected():
            raise ContractError("execution_interrupted")

    def work() -> InitiationDetail:
        records = _records(request, manager)
        # Scope the request before reporting any global runner contention.
        records.get(identity)
        # Avoid opening a dedicated session for each contender in this process.
        # PostgreSQL still fences execution across processes.
        runner = request.app.state.contract_runner
        if not runner.acquire(blocking=False):
            raise ContractError("execution_busy")
        try:
            result = execute_contract(
                request.app.state.settings, manager, identity, operation=operation, expected_attempt=expected_attempt,
                abandoned_advance_id=abandoned_advance_id, reverify=reverify,
            )
        finally:
            runner.release()
        return InitiationDetail.model_validate(records.get(identity)).model_copy(update={"current_revision_id": result.id})

    try:
        return await run_in_threadpool(work)
    except asyncio.CancelledError:
        interrupted.set()
        raise


@router.post("/{initiation_id}/start")
async def start_initiation(request: Request, manager: Manager, initiation_id: UUID,
                           body: StartInitiation) -> InitiationDetail:
    return await _advance(request, manager, initiation_id, operation="start", expected_attempt=body.expected_attempt)


@router.post("/{initiation_id}/retry")
async def retry_initiation(request: Request, manager: Manager, initiation_id: UUID,
                           body: RetryInitiation) -> InitiationDetail:
    return await _advance(request, manager, initiation_id, operation="retry", expected_attempt=body.expected_attempt,
                          abandoned_advance_id=body.abandoned_advance_id)


class PlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision_id: UUID
    expected_attempt: Annotated[int, Field(strict=True, ge=0, le=MAX_PLANNING_ATTEMPTS)]
    abandoned_advance_id: UUID | None = None


@router.get("/{initiation_id}/planning")
def get_planning(request: Request, manager: Manager, initiation_id: UUID) -> PlanningStatus:
    return planning_status(_database(request).engine, manager, initiation_id)


@router.post("/{initiation_id}/planning")
async def start_planning(request: Request, manager: Manager, initiation_id: UUID, body: PlanRequest) -> PlanningStatus:
    interrupted = Event()

    async def reverify() -> None:
        if interrupted.is_set() or await request.is_disconnected():
            raise ContractError("execution_interrupted")
        await _reverify_subject(request, manager)
        if interrupted.is_set() or await request.is_disconnected():
            raise ContractError("execution_interrupted")

    def work() -> PlanningStatus:
        database = _database(request)
        current = planning_status(database.engine, manager, initiation_id)
        if current.contract_revision_id != body.expected_revision_id:
            raise ContractError("revision_changed")
        if current.plan is not None:
            return current
        if not current.available:
            raise ContractError("planning_not_ready")
        if current.attempts != body.expected_attempt:
            raise ContractError("attempt_changed")
        settings = request.app.state.settings
        if current.attempts < MAX_PLANNING_ATTEMPTS and not generation_available(settings, settings.planning_model):
            raise ContractError("planning_unavailable")
        runner = request.app.state.contract_runner
        if not runner.acquire(blocking=False):
            raise ContractError("execution_busy")
        try:
            execute_planning(settings, database, manager, initiation_id, body.expected_revision_id,
                             body.expected_attempt, body.abandoned_advance_id, reverify)
        finally:
            runner.release()
        return planning_status(database.engine, manager, initiation_id)

    try:
        return await run_in_threadpool(work)
    except asyncio.CancelledError:
        interrupted.set()
        raise
