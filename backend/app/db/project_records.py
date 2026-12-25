"""Exact proposal decisions and atomic project materialization."""

from datetime import date, datetime
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel
from sqlalchemy import and_, insert, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.db.authorization import ManagerContext
from app.db.business_queries import Page, Pagination
from app.db.contract_execution import _clear_claim
from app.db.contract_records import ContractError, authorize, contract_transaction, extraction_source, initiation
from app.db.knowledge_records import KnowledgeRecords
from app.db.models import DocumentChunk, Employee, Initiation
from app.db.project_tables import approvals, capacity_reservations, milestones, projects, task_assignments, task_dependencies, tasks
from app.db.staffing_records import (
    StaffedProposal, StaffingSource, committed_minutes, read_staffed, resource_directory, staffing_audit, staffing_source,
)
from app.scheduling import DayMinutes, schedule_plan
from app.knowledge import KnowledgeSource


class DecisionResult(BaseModel):
    proposal_revision_id: UUID
    decision: Literal["approve", "reject"]
    project_id: UUID | None


class ProjectSummary(BaseModel):
    id: UUID
    initiation_id: UUID
    proposal_revision_id: UUID
    name: str
    start_date: date
    deadline: date
    created_at: datetime


class ProjectMilestone(BaseModel):
    id: UUID
    local_key: str
    title: str
    due_date: date


class ProjectTask(BaseModel):
    id: UUID
    local_key: str
    milestone_id: UUID
    title: str
    description: str | None
    effort_minutes: int
    planned_start: date
    planned_end: date
    requirements: list[str]
    source_refs: list[UUID]
    employee_id: UUID
    employee_name: str
    prerequisites: list[UUID]
    reservations: list[DayMinutes]


class ProjectDetail(ProjectSummary):
    milestones: list[ProjectMilestone]
    tasks: list[ProjectTask]


def _record_decision(session: Session, manager: ManagerContext, row: Initiation, target: UUID,
                     decision: Literal["approve", "reject"], note: str | None) -> UUID:
    identity = uuid4()
    session.execute(insert(approvals).values(
        id=identity, organization_id=row.organization_id, initiation_id=row.id, proposal_revision_id=target,
        actor_id=manager.profile_id, decision=decision, note=note,
    ))
    staffing_audit(session, row, manager, "proposal_approved" if decision == "approve" else "proposal_rejected",
                   "proposal_revision", target, approval_id=str(identity))
    return identity


def _materialize(session: Session, row: Initiation, source: StaffingSource, staffed: StaffedProposal,
                 approval: UUID) -> UUID:
    org, identity = row.organization_id, uuid4()
    plan = staffed.plan
    window = plan.schedule.window
    name = source.contract.facts.identity.project_name.value or f"{source.contract.facts.manager_inputs.client_name} project"
    if window is None:
        raise ContractError("approval_blocked")
    session.execute(insert(projects).values(
        id=identity, organization_id=org, initiation_id=row.id, client_id=row.client_id, name=name,
        proposal_revision_id=staffed.id, approval_id=approval, start_date=window.start, deadline=window.deadline,
    ))
    milestone_ids = {number: uuid4() for number in range(1, len(plan.draft.milestones) + 1)}
    session.execute(insert(milestones), [
        dict(id=milestone_ids[number], organization_id=org, project_id=identity, local_key=str(number),
             title=title, due_date=plan.schedule.milestone_dates[str(number)])
        for number, title in enumerate(plan.draft.milestones, 1)
    ])
    task_ids = {item.task: uuid4() for item in plan.schedule.tasks}
    assignment_ids = {number: uuid4() for number in task_ids}
    descriptions = dict(enumerate(plan.draft.tasks, 1))
    session.execute(insert(tasks), [
        dict(id=task_ids[item.task], organization_id=org, project_id=identity,
             milestone_id=milestone_ids[descriptions[item.task].milestone], local_key=str(item.task),
             title=descriptions[item.task].title, description=descriptions[item.task].outcome,
             effort_minutes=descriptions[item.task].effort_minutes, planned_start=item.start, planned_end=item.end,
             requirements=descriptions[item.task].requirements,
             source_refs=[str(plan.draft.sources[number - 1].chunk_id) for number in descriptions[item.task].sources])
        for item in plan.schedule.tasks
    ])
    dependencies = [dict(organization_id=org, project_id=identity, task_id=task_ids[number],
                         prerequisite_task_id=task_ids[parent])
                    for number, task in descriptions.items() for parent in task.prerequisites]
    if dependencies:
        session.execute(insert(task_dependencies), dependencies)
    session.execute(insert(task_assignments), [
        dict(id=assignment_ids[item.task], organization_id=org, project_id=identity, task_id=task_ids[item.task],
             employee_id=item.employee_id)
        for item in plan.schedule.tasks
    ])
    session.execute(insert(capacity_reservations), [
        dict(organization_id=org, assignment_id=assignment_ids[item.task], employee_id=item.employee_id,
             work_date=reservation.date, minutes=reservation.minutes)
        for item in plan.schedule.tasks for reservation in item.reservations
    ])
    return identity


def decide_proposal(engine: Engine, manager: ManagerContext, initiation_id: UUID, target: UUID,
                    decision: Literal["approve", "reject"], note: str | None = None) -> DecisionResult:
    with contract_transaction(engine) as session:
        authorize(session, manager)
        row = initiation(session, manager, initiation_id, lock=True)
        org = row.organization_id
        authorize(session, manager)
        prior = session.execute(select(projects.c.id, projects.c.proposal_revision_id).where(
            projects.c.organization_id == org, projects.c.initiation_id == row.id,
        )).one_or_none()
        if prior:
            if prior.proposal_revision_id != target or decision != "approve":
                raise ContractError("proposal_changed")
            return DecisionResult(proposal_revision_id=target, decision="approve", project_id=prior.id)
        previous_decision = session.scalar(select(approvals.c.decision).where(
            approvals.c.organization_id == org, approvals.c.initiation_id == row.id,
            approvals.c.proposal_revision_id == target,
        ))
        if previous_decision is not None:
            if previous_decision == decision == "reject":
                return DecisionResult(proposal_revision_id=target, decision="reject", project_id=None)
            raise ContractError("proposal_changed")
        source = staffing_source(session, row, target)
        if (row.stage, row.workflow_status, row.pending_action) != ("proposal_review", "waiting", "proposal_review"):
            raise ContractError("approval_blocked")
        staffed = read_staffed(session, row, source.latest, source)
        if decision == "reject":
            _record_decision(session, manager, row, target, decision, note)
            row.pending_action = None
            _clear_claim(row, "rejected", None)
            return DecisionResult(proposal_revision_id=target, decision="reject", project_id=None)
        plan = staffed.plan
        if staffed.needs_reschedule:
            raise ContractError("capacity_conflict")
        if not staffed.approvable or plan.schedule.window is None:
            raise ContractError("approval_blocked")
        extraction_source(session, row)
        quoted = {citation.chunk_id: citation for citation in plan.draft.sources}
        evidence = session.execute(KnowledgeRecords.scoped_passages(org).where(DocumentChunk.id.in_(quoted))).mappings()
        if not quoted or {item["chunk_id"]: KnowledgeSource.model_validate(item) for item in evidence} != quoted:
            raise ContractError("proposal_evidence_changed")
        employee_ids = {assignment.employee_id for assignment in plan.assignments}
        locked = session.scalars(select(Employee.id).where(Employee.organization_id == org, Employee.id.in_(employee_ids))
                                 .order_by(Employee.id).with_for_update(of=Employee)).all()
        # READ COMMITTED sees changes made by a transaction that held the employee locks first.
        resources = resource_directory(session, org, identities=locked)
        booked = committed_minutes(session, org, locked, plan.schedule.window)
        validated = schedule_plan(source.contract.facts, source.base.draft, plan.assignments, resources, booked,
                                  approved=plan.schedule)
        authorize(session, manager)
        if set(locked) == employee_ids and validated.feasible:
            approval = _record_decision(session, manager, row, target, decision, note)
            project_id = _materialize(session, row, source, staffed, approval)
            row.pending_action = None
            row.stage = "communication"
            _clear_claim(row, "ready", None)
            staffing_audit(session, row, manager, "project_created", "project", project_id,
                           proposal_revision_id=str(target), approval_id=str(approval))
            return DecisionResult(proposal_revision_id=target, decision="approve", project_id=project_id)
        staffing_audit(session, row, manager, "project_capacity_conflict", "proposal_revision", target,
                       error="capacity_conflict")
    raise ContractError("capacity_conflict")


def list_projects(engine: Engine, manager: ManagerContext, page: Pagination) -> Page[ProjectSummary]:
    with contract_transaction(engine) as session:
        authorize(session, manager)
        items = session.execute(select(projects).where(projects.c.organization_id == manager.organization_id)
                                .order_by(projects.c.created_at.desc(), projects.c.id)
                                .offset(page.offset).limit(page.limit + 1)).mappings().all()
        return Page[ProjectSummary](items=[ProjectSummary.model_validate(item) for item in items[:page.limit]],
                                    limit=page.limit, offset=page.offset, has_more=len(items) > page.limit)


def project_detail(engine: Engine, manager: ManagerContext, identity: UUID) -> ProjectDetail:
    with contract_transaction(engine) as session:
        authorize(session, manager)
        return read_project(session, manager.organization_id, identity)


def read_project(session: Session, org: UUID, identity: UUID) -> ProjectDetail:
    base = session.execute(select(projects).where(projects.c.organization_id == org,
                                                  projects.c.id == identity)).mappings().one_or_none()
    if base is None:
        raise ContractError("project_not_found")
    phases = session.execute(select(milestones).where(
        milestones.c.organization_id == org, milestones.c.project_id == identity,
    ).order_by(milestones.c.due_date, milestones.c.id)).mappings().all()
    task, assignment, reservation = tasks.c, task_assignments.c, capacity_reservations.c
    joined = tasks.join(task_assignments, and_(
        assignment.organization_id == task.organization_id, assignment.project_id == task.project_id,
        assignment.task_id == task.id,
    )).join(Employee, and_(Employee.organization_id == assignment.organization_id, Employee.id == assignment.employee_id))
    rows = session.execute(select(tasks, assignment.id.label("assignment_id"), assignment.employee_id,
                                  Employee.display_name.label("employee_name")).select_from(joined).where(
        task.organization_id == org, task.project_id == identity,
    ).order_by(task.planned_start, task.id)).mappings().all()
    edges: dict[UUID, list[UUID]] = {row["id"]: [] for row in rows}
    for dependent, prerequisite in session.execute(select(task_dependencies.c.task_id,
            task_dependencies.c.prerequisite_task_id).where(
        task_dependencies.c.organization_id == org, task_dependencies.c.project_id == identity,
    ).order_by(task_dependencies.c.prerequisite_task_id)):
        edges[dependent].append(prerequisite)
    allocations: dict[UUID, list[DayMinutes]] = {row["assignment_id"]: [] for row in rows}
    for assignment_id, work_date, minutes in session.execute(select(
        reservation.assignment_id, reservation.work_date, reservation.minutes,
    ).where(reservation.organization_id == org, reservation.assignment_id.in_(allocations)).order_by(reservation.work_date)):
        allocations[assignment_id].append(DayMinutes(date=work_date, minutes=minutes))
    return ProjectDetail(**base, milestones=[ProjectMilestone.model_validate(item) for item in phases],
                         tasks=[ProjectTask(**row, prerequisites=edges[row["id"]],
                                            reservations=allocations[row["assignment_id"]]) for row in rows])
