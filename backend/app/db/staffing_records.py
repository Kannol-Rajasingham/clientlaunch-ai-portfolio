"""Durable staffing claims and immutable staffed proposal revisions."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, timedelta
from json import dumps
from typing import Literal
from uuid import UUID, uuid4

from pydantic import Field, ValidationError
from sqlalchemy import and_, exists, func, insert, select
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.contract_analysis.schemas import ContractFactsV1, StrictModel
from app.db.authorization import ManagerContext
from app.db.contract_execution import _clear_claim, _owns_runner_lock, _runner_lock
from app.db.contract_records import (
    ContractError, RevisionSnapshot, authorize, bound_transaction, contract_transaction, initiation, read_snapshot, revision,
)
from app.db.models import AuditEvent, Employee, EmployeeSkill, Initiation, ProposalRevision, Skill
from app.db.planning_records import SavedPlan, _confirmed, _current, _proposal, _saved
from app.db.project_tables import approvals, capacity_reservations, projects
from app.planning import Draft, ValidationReport
from app.scheduling import (
    AllocationCandidates, Assignment, DayMinutes, Reservations, Resource, Schedule, WorkWindow, monday, project_window,
    residual, schedule_plan, skill_key, weekly_totals, workdays,
)

MAX_ALLOCATION_ATTEMPTS = 2
MAX_RECOVERY_CANDIDATES_PER_SKILL_GROUP = 100
STAFFING_FAILURES = {"allocation_unavailable", "allocation_invalid_output", "allocation_invalid_tool",
                     "invalid_staffing_assignment", "staffing_blocked"}
_CLAIMS = ("staffing_claimed", "staffing_recovered")


class StaffedData(StrictModel):
    base_plan_id: UUID
    preceding_revision_id: UUID
    draft: Draft
    assignments: list[Assignment]
    schedule: Schedule


class TaskAllocationOutcome(StrictModel):
    task: int
    employee_id: UUID | None
    unassigned_reason: str | None


class StaffedProposal(StrictModel):
    id: UUID
    revision_no: int
    contract_revision_id: UUID
    source: str
    plan: StaffedData
    validation: ValidationReport
    decision: Literal["approve", "reject"] | None
    approvable: bool
    needs_reschedule: bool
    employee_names: dict[str, str]
    task_outcomes: list[TaskAllocationOutcome] = Field(default_factory=list)


class StaffedSummary(StrictModel):
    id: UUID
    revision_no: int
    validation_status: str
    source: str


class StaffingStatus(StrictModel):
    workflow_status: str
    stage: str
    attempts: int
    advance_id: UUID | None
    error_code: str | None
    base_plan: SavedPlan | None
    window: WorkWindow | None
    latest: StaffedProposal | None
    history: list[StaffedSummary]
    project_id: UUID | None
    can_assign: bool
    can_allocate: bool


class EmployeeAvailability(StrictModel):
    id: UUID
    name: str
    skills: list[str]
    weekly_minutes: int
    remaining: list[DayMinutes]


def resource_directory(session: Session, org: UUID, *, identities: list[UUID] | None = None,
                       skills: list[str] | None = None, limit: int = 100) -> dict[UUID, Resource]:
    eligible = select(Employee.id, Employee.display_name, Employee.weekly_capacity_minutes).where(
        Employee.organization_id == org, Employee.is_active.is_(True),
    )
    if identities is not None:
        eligible = eligible.where(Employee.id.in_(identities))
    if skills:
        matching = select(EmployeeSkill.employee_id).join(Skill, and_(
            Skill.organization_id == EmployeeSkill.organization_id, Skill.id == EmployeeSkill.skill_id,
        )).where(EmployeeSkill.organization_id == org, Skill.slug.in_(skills)).group_by(
            EmployeeSkill.employee_id,
        ).having(func.count() == len(set(skills)))
        eligible = eligible.where(Employee.id.in_(matching))
    rows = session.execute(eligible.order_by(Employee.display_name, Employee.id).limit(limit)).all()
    memberships: dict[UUID, set[str]] = {item.id: set() for item in rows}
    if memberships:
        for employee_id, slug in session.execute(select(EmployeeSkill.employee_id, Skill.slug).join(Skill, and_(
            Skill.organization_id == EmployeeSkill.organization_id, Skill.id == EmployeeSkill.skill_id,
        )).where(EmployeeSkill.organization_id == org, EmployeeSkill.employee_id.in_(memberships))):
            memberships[employee_id].add(slug)
    return {item.id: Resource(item.id, item.display_name, frozenset(memberships[item.id]),
                              item.weekly_capacity_minutes) for item in rows}


def committed_minutes(session: Session, org: UUID, employees: list[UUID], window: WorkWindow) -> Reservations:
    capacity = capacity_reservations.c
    end = date.fromordinal(min(monday(window.deadline).toordinal() + 6, date.max.toordinal()))
    rows = session.execute(select(capacity.employee_id, capacity.work_date, func.sum(capacity.minutes)).where(
        capacity.organization_id == org, capacity.employee_id.in_(employees),
        capacity.work_date.between(monday(window.start), end),
    ).group_by(capacity.employee_id, capacity.work_date))
    return {(employee, day): minutes for employee, day, minutes in rows}


def availability(session: Session, org: UUID, directory: dict[UUID, Resource],
                 window: WorkWindow) -> list[EmployeeAvailability]:
    return availability_snapshot(directory, window, committed_minutes(session, org, list(directory), window))


def availability_snapshot(directory: dict[UUID, Resource], window: WorkWindow,
                          committed: Reservations) -> list[EmployeeAvailability]:
    weekly = weekly_totals(committed)
    return [EmployeeAvailability(id=item.id, name=item.name, skills=sorted(item.skills), weekly_minutes=item.weekly_minutes,
                                 remaining=[DayMinutes(date=day, minutes=residual(item, day, committed, weekly))
                                            for day in workdays(window.start, window.deadline)])
            for item in directory.values()]


def staffing_audit(session: Session, row: Initiation, manager: ManagerContext, event: str, object_kind: str,
                   object_id: UUID, *, error: str | None = None, **details: object) -> None:
    if error is not None:
        details["error_code"] = error
    session.execute(insert(AuditEvent).values(
        organization_id=row.organization_id, initiation_id=row.id, actor_kind="manager", actor_profile_id=manager.profile_id,
        event_type=event, object_type=object_kind, object_id=object_id, result="failed" if error else "success", details=details,
    ))


@dataclass(frozen=True, slots=True)
class StaffingSource:
    contract: RevisionSnapshot
    base: SavedPlan
    latest: ProposalRevision


def staffing_source(session: Session, row: Initiation, expected: UUID | None = None) -> StaffingSource:
    current = revision(session, row)
    if current is None:
        raise ContractError("staffing_not_ready")
    contract = _current(session, row, current.id)
    base = _proposal(session, row, current.id)
    if base is None:
        raise ContractError("staffing_not_ready")
    latest = session.scalars(select(ProposalRevision).where(
        ProposalRevision.organization_id == row.organization_id, ProposalRevision.initiation_id == row.id,
        ProposalRevision.contract_revision_id == current.id,
    ).order_by(ProposalRevision.revision_no.desc()).limit(1)).one()
    if expected is not None and latest.id != expected:
        raise ContractError("proposal_changed")
    return StaffingSource(contract, _saved(base), latest)


def read_staffed(session: Session, row: Initiation, record: ProposalRevision, source: StaffingSource,
                 *, current: bool = True) -> StaffedProposal:
    try:
        if record.schema_version != 2:
            raise ContractError("invalid_snapshot")
        plan = StaffedData.model_validate_json(dumps(record.plan))
        validation = ValidationReport.model_validate_json(dumps(record.validation_report))
    except ValidationError:
        raise ContractError("invalid_snapshot") from None
    if (plan.base_plan_id != source.base.id or plan.draft != source.base.draft or validation != source.base.validation
            or record.contract_revision_id != source.contract.id):
        raise ContractError("invalid_snapshot")
    previous = session.scalar(select(ProposalRevision.id).where(
        ProposalRevision.organization_id == row.organization_id, ProposalRevision.initiation_id == row.id,
        ProposalRevision.contract_revision_id == record.contract_revision_id,
        ProposalRevision.revision_no < record.revision_no,
    ).order_by(ProposalRevision.revision_no.desc()).limit(1))
    if previous != plan.preceding_revision_id:
        raise ContractError("invalid_snapshot")
    decision = session.scalar(select(approvals.c.decision).where(
        approvals.c.organization_id == row.organization_id, approvals.c.proposal_revision_id == record.id,
    ))
    conflicted = session.scalar(select(exists().where(
        AuditEvent.organization_id == row.organization_id, AuditEvent.initiation_id == row.id,
        AuditEvent.event_type == "project_capacity_conflict", AuditEvent.object_type == "proposal_revision",
        AuditEvent.object_id == record.id, AuditEvent.result == "failed",
    ))) is True
    scheduled = {task.task: task.employee_id for task in plan.schedule.tasks}
    task_issues = {issue.task: issue.code for issue in plan.schedule.issues if issue.task is not None}
    plan_issue = next((issue.code for issue in plan.schedule.issues if issue.task is None), "unassigned")
    return StaffedProposal(
        id=record.id, revision_no=record.revision_no, contract_revision_id=record.contract_revision_id,
        source=record.source, plan=plan, validation=validation, decision=decision,
        employee_names={str(identity): name for identity, name in session.execute(select(Employee.id, Employee.display_name)
                        .where(Employee.organization_id == row.organization_id,
                               Employee.id.in_({item.employee_id for item in plan.assignments})))},
        task_outcomes=[TaskAllocationOutcome(task=number, employee_id=scheduled.get(number),
                                             unassigned_reason=None if number in scheduled else task_issues.get(number, plan_issue))
                       for number in range(1, len(plan.draft.tasks) + 1)],
        needs_reschedule=conflicted,
        approvable=(current and not conflicted and record.validation_status == "valid" and plan.schedule.feasible
                    and not source.contract.facts.gates.approval_blocked and decision is None
                    and (row.stage, row.workflow_status, row.pending_action) == ("proposal_review", "waiting", "proposal_review")
                    and record.id == source.latest.id),
    )


def _attempts(session: Session, row: Initiation, base_id: UUID) -> int:
    return session.scalar(select(func.count()).select_from(AuditEvent).where(
        AuditEvent.organization_id == row.organization_id, AuditEvent.initiation_id == row.id,
        AuditEvent.event_type.in_(_CLAIMS), AuditEvent.object_id == base_id,
    )) or 0


def _editable(row: Initiation) -> bool:
    return ((row.stage == "staffing" and row.workflow_status in ("ready", "failed"))
            or (row.stage == "proposal_review" and row.workflow_status in ("waiting", "rejected")))


def staffing_status(engine: Engine, manager: ManagerContext, identity: UUID) -> StaffingStatus:
    with contract_transaction(engine) as session:
        authorize(session, manager)
        row = initiation(session, manager, identity)
        current = revision(session, row) if row.stage in ("staffing", "proposal_review", "communication", "done") else None
        project_id = session.scalar(select(projects.c.id).where(
            projects.c.organization_id == row.organization_id, projects.c.initiation_id == row.id,
        ))
        source = None
        if current is not None and _confirmed(session, row, current.id) and _proposal(session, row, current.id) is not None:
            source = staffing_source(session, row)
        attempts = _attempts(session, row, source.base.id) if source else 0
        window = project_window(source.contract.facts) if source else None
        latest = None
        if source and source.latest.schema_version == 2:
            latest = read_staffed(session, row, source.latest, source)
        records = session.execute(select(
            ProposalRevision.id, ProposalRevision.revision_no, ProposalRevision.validation_status, ProposalRevision.source,
        ).where(
            ProposalRevision.organization_id == row.organization_id, ProposalRevision.initiation_id == row.id,
            ProposalRevision.schema_version == 2,
        ).order_by(ProposalRevision.revision_no.desc()).limit(50)).mappings()
        history = [StaffedSummary.model_validate(dict(record)) for record in records]
        return StaffingStatus(
            workflow_status=row.workflow_status, stage=row.stage, attempts=attempts,
            advance_id=row.advance_id if row.stage == "staffing" else None,
            error_code=row.last_error_code if row.last_error_code in STAFFING_FAILURES else None,
            base_plan=source.base if source else None, window=window, latest=latest, history=history, project_id=project_id,
            can_assign=source is not None and _editable(row) and project_id is None,
            can_allocate=source is not None and window is not None and not source.contract.facts.gates.scheduling_blocked
            and row.stage == "staffing" and row.workflow_status in ("ready", "failed", "running")
            and (row.workflow_status == "running" or attempts < MAX_ALLOCATION_ATTEMPTS),
        )


def _manual_schedule(session: Session, row: Initiation, source: StaffingSource, assignments: list[Assignment]) -> Schedule:
    employee_ids = list({assignment.employee_id for assignment in assignments})
    directory = resource_directory(session, row.organization_id, identities=employee_ids)
    tasks = source.base.draft.tasks
    if (directory.keys() != set(employee_ids)
            or len({assignment.task for assignment in assignments}) != len(assignments)
            or any(not 1 <= item.task <= len(tasks)
                   or not {skill_key(skill) for skill in tasks[item.task - 1].skills} <= directory[item.employee_id].skills
                   for item in assignments)):
        raise ContractError("invalid_staffing_assignment")
    window = project_window(source.contract.facts)
    existing = committed_minutes(session, row.organization_id, employee_ids, window) if window and employee_ids else {}
    schedule = schedule_plan(source.contract.facts, source.base.draft, assignments, directory, existing)
    if any(issue.code in {"invalid_assignment_reference", "skill_gap", "employee_unavailable"} for issue in schedule.issues):
        raise ContractError("invalid_staffing_assignment")
    return schedule


def recommend_schedule(
    facts: ContractFactsV1, draft: Draft, preferences: list[Assignment],
    find_resources: Callable[[list[str], int], dict[UUID, Resource]],
    find_committed: Callable[[list[UUID], WorkWindow], Reservations],
) -> Schedule:
    window = project_window(facts)
    if window is None:
        return schedule_plan(facts, draft, [], {}, {})
    task_groups = [tuple(sorted({skill_key(skill) for skill in task.skills})) for task in draft.tasks]
    limit = MAX_RECOVERY_CANDIDATES_PER_SKILL_GROUP
    rosters = {group: find_resources(list(group), limit + 1) for group in dict.fromkeys(task_groups)}
    preferred = {item.task: item.employee_id for item in preferences}
    resources: dict[UUID, Resource] = {}
    by_task: dict[int, list[UUID]] = {}
    truncated = set()
    for number, group in enumerate(task_groups, 1):
        roster = rosters[group]
        if len(roster) > limit:
            truncated.add(number)
        eligible = [identity for identity, resource in roster.items() if set(group) <= resource.skills][:limit]
        eligible.sort(key=lambda identity: identity != preferred.get(number))
        by_task[number] = eligible
        resources.update((identity, roster[identity]) for identity in eligible)
    existing = find_committed(list(resources), window) if resources else {}
    candidates = AllocationCandidates(by_task, frozenset(truncated))
    first = schedule_plan(facts, draft, [], resources, existing, candidates=candidates)
    if first.feasible or not first.tasks:
        return first
    repaired = schedule_plan(facts, draft, [], resources, existing, candidates=replace(candidates, earliest_finish=True))
    return repaired if repaired.feasible or len(repaired.tasks) > len(first.tasks) else first


def _automatic_schedule(session: Session, row: Initiation, source: StaffingSource, preferences: list[Assignment]) -> Schedule:
    return recommend_schedule(
        source.contract.facts, source.base.draft, preferences,
        lambda skills, limit: resource_directory(session, row.organization_id, skills=skills, limit=limit),
        lambda employees, window: committed_minutes(session, row.organization_id, employees, window),
    )


def _save_staffed(session: Session, row: Initiation, manager: ManagerContext, source: StaffingSource,
                  assignments: list[Assignment], *, edited: bool) -> UUID:
    if edited:
        schedule = _manual_schedule(session, row, source, assignments)
    else:
        schedule = _automatic_schedule(session, row, source, assignments)
        assignments = [Assignment(task=task.task, employee_id=task.employee_id) for task in schedule.tasks]
    snapshot = StaffedData(base_plan_id=source.base.id, preceding_revision_id=source.latest.id, draft=source.base.draft,
                           assignments=sorted(assignments, key=lambda item: item.task), schedule=schedule)
    number = session.scalar(select(func.max(ProposalRevision.revision_no)).where(
        ProposalRevision.organization_id == row.organization_id, ProposalRevision.initiation_id == row.id,
    )) or 0
    authorize(session, manager)
    identity = uuid4()
    session.execute(insert(ProposalRevision).values(
        id=identity, organization_id=row.organization_id, initiation_id=row.id, contract_revision_id=source.contract.id,
        revision_no=number + 1, schema_version=2, plan=snapshot.model_dump(mode="json"),
        validation_report=source.base.validation.model_dump(mode="json"), validation_status="valid" if schedule.feasible else "invalid",
        created_by=manager.profile_id, source="manager_edit" if edited else ("initial" if source.latest.schema_version == 1 else "repair"),
    ))
    row.pending_action = "proposal_review" if schedule.feasible else None
    row.stage = "proposal_review" if schedule.feasible else "staffing"
    _clear_claim(row, "waiting" if schedule.feasible else "ready", None)
    staffing_audit(session, row, manager, "staffed_proposal_saved", "proposal_revision", identity,
                   contract_revision_id=str(source.contract.id), preceding_revision_id=str(source.latest.id))
    return identity


def edit_staffed(engine: Engine, manager: ManagerContext, identity: UUID, expected: UUID,
                 assignments: list[Assignment]) -> UUID:
    with contract_transaction(engine) as session:
        authorize(session, manager)
        row = initiation(session, manager, identity, lock=True)
        if not _editable(row):
            raise ContractError("staffing_not_ready")
        return _save_staffed(session, row, manager, staffing_source(session, row, expected), assignments, edited=True)


def staffed_revision(engine: Engine, manager: ManagerContext, identity: UUID, target: UUID) -> StaffedProposal:
    with contract_transaction(engine) as session:
        authorize(session, manager)
        row = initiation(session, manager, identity)
        record = session.scalar(select(ProposalRevision).where(
            ProposalRevision.organization_id == row.organization_id, ProposalRevision.initiation_id == row.id,
            ProposalRevision.id == target, ProposalRevision.schema_version == 2,
        ))
        if record is None:
            raise ContractError("proposal_not_found")
        current = revision(session, row)
        if current is not None and current.id == record.contract_revision_id and _confirmed(session, row, current.id):
            return read_staffed(session, row, record, staffing_source(session, row))
        stored_contract = revision(session, row, record.contract_revision_id)
        base = _proposal(session, row, record.contract_revision_id)
        if stored_contract is None or base is None:
            raise ContractError("invalid_snapshot")
        return read_staffed(session, row, record, StaffingSource(read_snapshot(stored_contract), _saved(base), record),
                            current=False)


@dataclass(frozen=True, slots=True)
class StaffingAdvance:
    connection: Connection
    driver: object
    pid: int
    manager: ManagerContext
    identity: UUID
    advance_id: UUID
    source: StaffingSource

    @contextmanager
    def _transition(self) -> Iterator[tuple[Session, Initiation]]:
        conn = self.connection
        if conn.closed or conn.invalidated or conn.connection.driver_connection is not self.driver:
            raise ContractError("execution_session_lost")
        with Session(conn, expire_on_commit=False) as session, session.begin():
            bound_transaction(session)
            if not _owns_runner_lock(session, self.pid):
                raise ContractError("execution_session_lost")
            row = initiation(session, self.manager, self.identity, lock=True)
            authorize(session, self.manager)
            if (row.stage, row.workflow_status, row.advance_id) != ("staffing", "running", self.advance_id):
                raise ContractError("stale_execution_claim")
            current = staffing_source(session, row, self.source.latest.id)
            if current.contract != self.source.contract:
                raise ContractError("revision_changed")
            yield session, row

    def check_active(self) -> None:
        with self._transition():
            pass

    def publish(self, assignments: list[Assignment]) -> None:
        with self._transition() as (session, row):
            _save_staffed(session, row, self.manager, self.source, assignments, edited=False)

    def fail(self, code: str, *, provider_failure: dict[str, str | int | None] | None = None) -> None:
        with self._transition() as (session, row):
            safe = code if code in STAFFING_FAILURES else "allocation_unavailable"
            _clear_claim(row, "failed", safe)
            details: dict[str, object] = {"advance_id": str(self.advance_id)}
            if provider_failure is not None:
                details["provider_failure"] = provider_failure
            staffing_audit(session, row, self.manager, "staffing_failed", "proposal_revision", self.source.base.id,
                           error=safe, **details)


@contextmanager
def claim_staffing(engine: Engine, manager: ManagerContext, identity: UUID, *, expected: UUID,
                   expected_attempt: int, recovery: UUID | None) -> Iterator[StaffingAdvance]:
    if not isinstance(engine.pool, NullPool):
        raise ContractError("dedicated_session_required")
    try:
        with engine.connect() as conn, _runner_lock(conn, lambda session: authorize(session, manager)) as pid:
            with Session(conn, expire_on_commit=False) as session, session.begin():
                bound_transaction(session)
                authorize(session, manager)
                row = initiation(session, manager, identity, lock=True)
                authorize(session, manager)
                if not _owns_runner_lock(session, pid):
                    raise ContractError("execution_session_lost")
                source = staffing_source(session, row, expected)
                if row.stage != "staffing" or source.contract.facts.gates.scheduling_blocked or not project_window(source.contract.facts):
                    raise ContractError("staffing_not_ready")
                attempts = _attempts(session, row, source.base.id)
                if attempts != expected_attempt:
                    raise ContractError("attempt_changed")
                if recovery is not None:
                    if row.workflow_status != "running" or row.advance_id != recovery:
                        raise ContractError("stale_execution_claim")
                elif session.scalar(select(exists().where(Initiation.workflow_status == "running"))):
                    raise ContractError("execution_recovery_required")
                elif row.workflow_status not in ("ready", "failed"):
                    raise ContractError("staffing_not_ready")
                if attempts >= MAX_ALLOCATION_ATTEMPTS:
                    if recovery is None:
                        raise ContractError("staffing_attempts_exhausted")
                    _clear_claim(row, "failed", "allocation_unavailable")
                    staffing_audit(session, row, manager, "staffing_failed", "proposal_revision", source.base.id,
                                   error="allocation_unavailable", advance_id=str(recovery))
                    claim = None
                else:
                    claim = uuid4()
                    row.advance_id, row.workflow_status, row.last_error_code = claim, "running", None
                    row.advance_started_at = row.updated_at = func.now()
                    staffing_audit(session, row, manager, "staffing_recovered" if recovery else "staffing_claimed",
                                   "proposal_revision", source.base.id, advance_id=str(claim))
            if claim is None:
                raise ContractError("staffing_attempts_exhausted")
            yield StaffingAdvance(conn, conn.connection.driver_connection, pid, manager, identity, claim, source)
    except SQLAlchemyError:
        raise ContractError("database_unavailable") from None
