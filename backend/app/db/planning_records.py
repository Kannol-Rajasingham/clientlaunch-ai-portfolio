"""Durable planning attempts and append-only grounded drafts."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from json import dumps
from uuid import UUID, uuid4

from pydantic import BaseModel, ValidationError
from sqlalchemy import exists, func, insert, select
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.db.authorization import ManagerContext
from app.db.contract_execution import _clear_claim, _owns_runner_lock, _runner_lock
from app.db.contract_records import (
    ContractError, RevisionSnapshot, authorize, bound_transaction, contract_transaction, initiation, read_snapshot, revision,
)
from app.db.knowledge_records import KnowledgeRecords
from app.db.models import AuditEvent, DocumentChunk, Initiation, ProposalRevision
from app.knowledge import KnowledgeHit
from app.planning import Candidate, Draft, PlanningError, PlanningProviderFailure, ValidationReport, validate_plan

MAX_PLANNING_ATTEMPTS = 2
_CLAIM_EVENTS = ("planning_claimed", "planning_recovered")
PLAN_FAILURES = {
    "planning_blocked", "planning_insufficient_knowledge", "planning_retrieval_unavailable", "planning_unavailable",
    "planning_invalid_draft", "planning_attempts_exhausted", "planning_input_limit",
}


class SavedPlan(BaseModel):
    id: UUID
    contract_revision_id: UUID
    revision_no: int
    draft: Draft
    validation: ValidationReport


class PlanningStatus(BaseModel):
    contract_revision_id: UUID | None
    available: bool
    workflow_status: str
    stage: str
    attempts: int
    advance_id: UUID | None
    error_code: str | None
    plan: SavedPlan | None


def _confirmed(session: Session, row: Initiation, revision_id: UUID) -> bool:
    return session.scalar(select(exists().where(
        AuditEvent.organization_id == row.organization_id, AuditEvent.initiation_id == row.id,
        AuditEvent.event_type == "contract_confirmed", AuditEvent.actor_kind == "manager", AuditEvent.result == "success",
        AuditEvent.object_type == "contract_revision", AuditEvent.object_id == revision_id,
    ))) is True


def _current(session: Session, row: Initiation, expected: UUID) -> RevisionSnapshot:
    current = revision(session, row)
    if current is None or current.id != expected:
        raise ContractError("revision_changed")
    if not _confirmed(session, row, expected):
        raise ContractError("planning_not_ready")
    snapshot = read_snapshot(current)
    if snapshot.evidence.sow_version_id != row.sow_version_id:
        raise ContractError("source_snapshot_mismatch")
    if snapshot.facts.gates.planning_blocked:
        raise ContractError("planning_blocked")
    return snapshot


def _attempts(session: Session, row: Initiation, revision_id: UUID) -> int:
    return session.scalar(select(func.count(AuditEvent.id)).where(
        AuditEvent.organization_id == row.organization_id, AuditEvent.initiation_id == row.id,
        AuditEvent.event_type.in_(_CLAIM_EVENTS), AuditEvent.details["contract_revision_id"].astext == str(revision_id),
    )) or 0


def _proposal(session: Session, row: Initiation, revision_id: UUID) -> ProposalRevision | None:
    return session.scalar(select(ProposalRevision).where(
        ProposalRevision.organization_id == row.organization_id, ProposalRevision.initiation_id == row.id,
        ProposalRevision.contract_revision_id == revision_id, ProposalRevision.validation_status == "valid",
        ProposalRevision.schema_version == 1,
    ).order_by(ProposalRevision.revision_no.desc()).limit(1))


def _saved(item: ProposalRevision) -> SavedPlan:
    try:
        if item.schema_version != 1:
            raise ContractError("invalid_snapshot")
        return SavedPlan(
            id=item.id, contract_revision_id=item.contract_revision_id, revision_no=item.revision_no,
            draft=Draft.model_validate_json(dumps(item.plan)),
            validation=ValidationReport.model_validate_json(dumps(item.validation_report)),
        )
    except ValidationError:
        raise ContractError("invalid_snapshot") from None


def planning_status(engine: Engine, manager: ManagerContext, identity: UUID) -> PlanningStatus:
    with contract_transaction(engine) as session:
        authorize(session, manager)
        row = initiation(session, manager, identity)
        current = revision(session, row)
        confirmed = current is not None and _confirmed(session, row, current.id)
        available = bool(confirmed and not read_snapshot(current).facts.gates.planning_blocked)
        plan = _proposal(session, row, current.id) if available else None
        return PlanningStatus(
            contract_revision_id=current.id if current else None, available=available and row.stage == "planning",
            workflow_status=row.workflow_status, stage=row.stage,
            attempts=_attempts(session, row, current.id) if current else 0,
            advance_id=row.advance_id if row.stage == "planning" else None,
            error_code=row.last_error_code if row.stage == "planning" and row.last_error_code in PLAN_FAILURES else None,
            plan=_saved(plan) if plan else None,
        )


def _audit(session: Session, row: Initiation, manager: ManagerContext, event: str, revision_id: UUID, advance_id: UUID,
           *, proposal_id: UUID | None = None, error: str | None = None,
           provider_failure: PlanningProviderFailure | None = None) -> None:
    details: dict[str, object] = {"contract_revision_id": str(revision_id), "advance_id": str(advance_id)}
    if error:
        details["error_code"] = error
    if provider_failure is not None:
        details["provider_failure"] = provider_failure.details.audit_fields(provider_failure.phase)
    session.execute(insert(AuditEvent).values(
        organization_id=row.organization_id, initiation_id=row.id, actor_kind="manager",
        actor_profile_id=manager.profile_id, event_type=event, result="failed" if error else "success",
        object_type="proposal_revision" if proposal_id is not None else "contract_revision",
        object_id=proposal_id or revision_id, details=details,
    ))


@dataclass(frozen=True, slots=True)
class PlanningAdvance:
    connection: Connection
    driver: object
    pid: int
    manager: ManagerContext
    identity: UUID
    advance_id: UUID
    source: RevisionSnapshot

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
            if (row.stage, row.workflow_status, row.advance_id) != ("planning", "running", self.advance_id):
                raise ContractError("stale_execution_claim")
            if _current(session, row, self.source.id) != self.source:
                raise ContractError("source_snapshot_mismatch")
            yield session, row

    def check_active(self) -> None:
        with self._transition():
            pass

    def publish(self, plan: Draft, report: ValidationReport) -> None:
        with self._transition() as (session, row):
            source_ids = [source.chunk_id for source in plan.sources]
            statement = KnowledgeRecords.scoped_passages(row.organization_id).where(DocumentChunk.id.in_(source_ids))
            evidence = {item["chunk_id"]: KnowledgeHit.model_validate(dict(item, similarity=0.0))
                        for item in session.execute(statement).mappings()}
            if set(evidence) != set(source_ids):
                raise ContractError("planning_source_changed")
            try:
                candidate = Candidate(milestones=plan.milestones, tasks=plan.tasks, assumptions=plan.assumptions,
                                      questions=plan.questions)
                verified = validate_plan(self.source.facts, candidate, [evidence[identity] for identity in source_ids],
                                         report.retrieval_calls, report.repair_rounds)
            except (PlanningError, ValidationError):
                raise ContractError("invalid_snapshot") from None
            if verified != (plan, report):
                raise ContractError("invalid_snapshot")
            number = session.scalar(select(func.max(ProposalRevision.revision_no)).where(
                ProposalRevision.organization_id == row.organization_id, ProposalRevision.initiation_id == row.id,
            )) or 0
            new_id = uuid4()
            session.execute(insert(ProposalRevision).values(
                id=new_id, organization_id=row.organization_id, initiation_id=row.id, contract_revision_id=self.source.id,
                revision_no=number + 1, schema_version=1, plan=plan.model_dump(mode="json"),
                validation_report=report.model_dump(mode="json"), validation_status="valid",
                created_by=self.manager.profile_id, source="initial",
            ))
            row.stage = "staffing"
            _clear_claim(row, "ready", None)
            _audit(session, row, self.manager, "planning_published", self.source.id, self.advance_id, proposal_id=new_id)

    def fail(self, code: str, *, provider_failure: PlanningProviderFailure | None = None) -> None:
        safe = code if code in PLAN_FAILURES else "planning_unavailable"
        with self._transition() as (session, row):
            _clear_claim(row, "failed", safe)
            _audit(session, row, self.manager, "planning_failed", self.source.id, self.advance_id, error=safe,
                   provider_failure=provider_failure)


@contextmanager
def planning_advance(
    engine: Engine, manager: ManagerContext, identity: UUID, expected_revision: UUID, expected_attempt: int,
    recovery: UUID | None,
) -> Iterator[PlanningAdvance | None]:
    if not isinstance(engine.pool, NullPool):
        raise ContractError("dedicated_session_required")
    try:
        with engine.connect() as conn, _runner_lock(conn, lambda session: authorize(session, manager)) as pid:
            with Session(conn, expire_on_commit=False) as session, session.begin():
                bound_transaction(session)
                row = initiation(session, manager, identity, lock=True)
                authorize(session, manager)
                if not _owns_runner_lock(session, pid):
                    raise ContractError("execution_session_lost")
                source = _current(session, row, expected_revision)
                saved = _proposal(session, row, source.id)
                advance = None
                if saved is None:
                    if row.stage != "planning" or row.pending_action is not None:
                        raise ContractError("planning_not_ready")
                    attempts = _attempts(session, row, source.id)
                    if attempts != expected_attempt:
                        raise ContractError("attempt_changed")
                    if recovery is not None:
                        if row.workflow_status != "running" or row.advance_id != recovery:
                            raise ContractError("stale_execution_claim")
                    elif session.scalar(select(exists().where(Initiation.workflow_status == "running"))):
                        raise ContractError("execution_recovery_required")
                    elif row.workflow_status not in ("ready", "failed"):
                        raise ContractError("planning_not_ready")
                    if attempts >= MAX_PLANNING_ATTEMPTS:
                        if recovery is not None:
                            _clear_claim(row, "failed", "planning_attempts_exhausted")
                            _audit(session, row, manager, "planning_failed", source.id, recovery,
                                   error="planning_attempts_exhausted")
                    else:
                        claim_id = uuid4()
                        row.advance_id, row.workflow_status, row.last_error_code = claim_id, "running", None
                        row.advance_started_at = row.updated_at = func.now()
                        event = "planning_recovered" if recovery is not None else "planning_claimed"
                        _audit(session, row, manager, event, source.id, claim_id)
                        advance = PlanningAdvance(conn, conn.connection.driver_connection, pid, manager, identity,
                                                  claim_id, source)
            if advance is None and saved is None:
                raise ContractError("planning_attempts_exhausted")
            yield advance
    except SQLAlchemyError:
        raise ContractError("database_unavailable") from None
