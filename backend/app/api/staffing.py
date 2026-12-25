"""Manager routes for staffing, exact proposal decisions and project readback."""

import asyncio
from datetime import date, timedelta
from threading import Event
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app.allocation_processing import execute_allocation
from app.api.initiations import InitiationRoute, Manager, _database, _reverify_subject
from app.db.business_queries import Page, Pagination
from app.db.contract_records import ContractError, authorize, contract_transaction, initiation
from app.db.project_records import DecisionResult, ProjectDetail, ProjectSummary, decide_proposal, list_projects, project_detail
from app.db.staffing_records import (
    MAX_ALLOCATION_ATTEMPTS, EmployeeAvailability, StaffedProposal, StaffingStatus, availability, edit_staffed,
    resource_directory, staffed_revision, staffing_source, staffing_status,
)
from app.scheduling import Assignment, WorkWindow, project_window, skill_key

router = APIRouter(route_class=InitiationRoute, tags=["Staffing and projects"])


class AllocateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision_id: UUID
    expected_attempt: Annotated[int, Field(strict=True, ge=0, le=MAX_ALLOCATION_ATTEMPTS)]
    abandoned_advance_id: UUID | None = None


class EditProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision_id: UUID
    assignments: Annotated[list[Assignment], Field(max_length=32)]


class DecideProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision_id: UUID
    decision: Literal["approve", "reject"]
    note: Annotated[str, Field(max_length=500)] | None = None


@router.get("/initiations/{initiation_id}/staffing")
def get_staffing(request: Request, manager: Manager, initiation_id: UUID) -> StaffingStatus:
    return staffing_status(_database(request).engine, manager, initiation_id)


@router.post("/initiations/{initiation_id}/staffing")
async def start_staffing(request: Request, manager: Manager, initiation_id: UUID, body: AllocateRequest) -> StaffingStatus:
    interrupted = Event()

    async def reverify() -> None:
        if interrupted.is_set() or await request.is_disconnected():
            raise ContractError("execution_interrupted")
        await _reverify_subject(request, manager)
        if interrupted.is_set() or await request.is_disconnected():
            raise ContractError("execution_interrupted")

    def work() -> StaffingStatus:
        database = _database(request)
        runner = request.app.state.contract_runner
        if not runner.acquire(blocking=False):
            raise ContractError("execution_busy")
        try:
            execute_allocation(request.app.state.settings, database, manager, initiation_id, body.expected_revision_id,
                               body.expected_attempt, body.abandoned_advance_id, reverify)
        finally:
            runner.release()
        return staffing_status(database.engine, manager, initiation_id)

    try:
        return await run_in_threadpool(work)
    except asyncio.CancelledError:
        interrupted.set()
        raise


@router.get("/initiations/{initiation_id}/staffing/availability")
def get_availability(request: Request, manager: Manager, initiation_id: UUID,
                     expected_revision_id: UUID, task: Annotated[int, Query(ge=1, le=32)],
                     start: date | None = None) -> list[EmployeeAvailability]:
    with contract_transaction(_database(request).engine) as session:
        authorize(session, manager)
        row = initiation(session, manager, initiation_id)
        source = staffing_source(session, row, expected_revision_id)
        window = project_window(source.contract.facts)
        if window is None or source.contract.facts.gates.scheduling_blocked:
            raise ContractError("staffing_not_ready")
        if not 1 <= task <= len(source.base.draft.tasks):
            raise ContractError("invalid_staffing_assignment")
        beginning = start or window.start
        if not window.start <= beginning <= window.deadline:
            raise ContractError("staffing_not_ready")
        end = beginning + timedelta(days=min(13, (window.deadline - beginning).days))
        skills = sorted({skill_key(skill) for skill in source.base.draft.tasks[task - 1].skills})
        candidates = resource_directory(session, manager.organization_id, skills=skills, limit=50)
        return availability(session, manager.organization_id, candidates, WorkWindow(start=beginning, deadline=end))


@router.post("/initiations/{initiation_id}/proposals")
def create_proposal(request: Request, manager: Manager, initiation_id: UUID, body: EditProposal) -> StaffedProposal:
    engine = _database(request).engine
    identity = edit_staffed(engine, manager, initiation_id, body.expected_revision_id, body.assignments)
    return staffed_revision(engine, manager, initiation_id, identity)


@router.get("/initiations/{initiation_id}/proposals/{revision_id}")
def get_proposal(request: Request, manager: Manager, initiation_id: UUID, revision_id: UUID) -> StaffedProposal:
    return staffed_revision(_database(request).engine, manager, initiation_id, revision_id)


@router.post("/initiations/{initiation_id}/decision")
def review_proposal(request: Request, manager: Manager, initiation_id: UUID, body: DecideProposal) -> DecisionResult:
    return decide_proposal(_database(request).engine, manager, initiation_id, body.expected_revision_id,
                           body.decision, body.note)


@router.get("/projects")
def get_projects(request: Request, manager: Manager, page: Annotated[Pagination, Query()]) -> Page[ProjectSummary]:
    return list_projects(_database(request).engine, manager, page)


@router.get("/projects/{project_id}")
def get_project(request: Request, manager: Manager, project_id: UUID) -> ProjectDetail:
    return project_detail(_database(request).engine, manager, project_id)
