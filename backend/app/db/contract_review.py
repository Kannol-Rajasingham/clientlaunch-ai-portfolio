"""Serialize manager commands against the exact current immutable revision."""

from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import func, insert, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.contract_analysis.review import Correction, ReviewValidationError, correct_snapshot, validate_review_snapshot
from app.contract_analysis.schemas import AnalysisSuccess, TrustedSourceV1
from app.db.authorization import ManagerContext
from app.db.contract_records import (
    ContractError, ExtractionSource, audit, authorize, contract_transaction, extraction_source, initiation,
    read_snapshot, revision,
)
from app.db.models import AuditEvent, ContractRevision, Initiation
from app.pdf_parser import ParsedPdf

ReviewStatus = Literal["waiting", "ready"]
ReviewStage = Literal["contract", "clarification", "planning"]
ReviewAction = Literal["contract_review", "clarification"] | None
ReviewState = tuple[ReviewStatus, ReviewStage, ReviewAction]

_REVIEW: ReviewState = ("waiting", "contract", "contract_review")
_CLARIFICATION: ReviewState = ("waiting", "clarification", "clarification")
_PLANNING: ReviewState = ("ready", "planning", None)


@dataclass(frozen=True, slots=True)
class ReviewResult:
    revision_id: UUID
    revision_no: int
    workflow_status: ReviewStatus
    stage: ReviewStage
    pending_action: ReviewAction
    replay: bool = False


@dataclass(frozen=True, slots=True)
class ReviewCommand:
    expected_revision_id: UUID
    request_key: UUID
    correction: Correction | None = field(default=None, repr=False)

    @property
    def event(self) -> Literal["contract_corrected", "contract_confirmed"]:
        return "contract_confirmed" if self.correction is None else "contract_corrected"

    @property
    def digest(self) -> str:
        payload = ""
        if self.correction is not None:
            # Keep pre-duration correction receipts replayable with their original serialized shape.
            exclude = {"project_duration"} if self.correction.project_duration is None else None
            payload = self.correction.model_dump_json(exclude=exclude)
        return sha256(f"{self.event}:{self.expected_revision_id}:{payload}".encode()).hexdigest()


def _latest(session: Session, row: Initiation, expected: UUID) -> ContractRevision:
    latest = revision(session, row)
    if latest is None:
        raise ContractError("revision_not_found")
    if latest.id != expected:
        if revision(session, row, expected) is None:
            raise ContractError("revision_not_found")
        raise ContractError("revision_changed")
    return latest


def _check_state(row: Initiation, command: ReviewCommand) -> None:
    state = (row.workflow_status, row.stage, row.pending_action)
    allowed = {_REVIEW} if command.correction is None else {_REVIEW, _CLARIFICATION, _PLANNING}
    if state not in allowed or row.advance_id is not None:
        raise ContractError("contract_review_not_ready")


def _replay(
    session: Session, row: Initiation, manager: ManagerContext, command: ReviewCommand,
) -> ReviewResult | None:
    event = session.scalar(select(AuditEvent).where(
        AuditEvent.organization_id == row.organization_id, AuditEvent.initiation_id == row.id,
        AuditEvent.actor_profile_id == manager.profile_id,
        AuditEvent.event_type.in_(("contract_corrected", "contract_confirmed")),
        AuditEvent.details["request_key"].astext == str(command.request_key),
    ))
    if event is None:
        return None
    if event.event_type != command.event or event.details.get("request_digest") != command.digest:
        raise ContractError("idempotency_conflict")
    record = (_latest(session, row, command.expected_revision_id) if command.correction is None
              else revision(session, row, event.object_id))
    state = {stage[1]: stage for stage in (_REVIEW, _CLARIFICATION, _PLANNING)}.get(event.details.get("stage"))
    if record is None or record.id != event.object_id or state is None:
        raise ContractError("invalid_snapshot")
    return ReviewResult(record.id, record.revision_no, *state, replay=True)


def execute_review(
    engine: Engine, manager: ManagerContext, identity: UUID, command: ReviewCommand,
    load_pdf: Callable[[ExtractionSource], ParsedPdf | str], refresh_bearer: Callable[[], None],
) -> ReviewResult:
    # Scope and preflight before Storage. Hold no transaction during external I/O or parsing.
    with contract_transaction(engine) as session:
        authorize(session, manager)
        row = initiation(session, manager, identity, lock=True)
        authorize(session, manager)
        if (replay := _replay(session, row, manager, command)) is not None:
            return replay
        record = _latest(session, row, command.expected_revision_id)
        _check_state(row, command)
        current = read_snapshot(record)
        source = extraction_source(session, row)
        authorize(session, manager)

    parsed = load_pdf(source)
    if isinstance(parsed, str):
        raise ContractError(parsed)
    if (parsed.sha256, parsed.byte_length, parsed.page_count) != (source.sha256, source.byte_size, source.page_count):
        raise ContractError("source_integrity_failed")
    trusted = TrustedSourceV1(source.identity.version_id, parsed, source.inputs)
    snapshot = AnalysisSuccess(facts=current.facts, evidence=current.evidence)
    new_id = uuid4()
    try:
        if command.correction is None:
            validate_review_snapshot(trusted, snapshot)
        else:
            snapshot = correct_snapshot(trusted, snapshot, command.correction, new_id, manager.profile_id)
    except ReviewValidationError as error:
        raise ContractError(error.code) from None
    refresh_bearer()

    with contract_transaction(engine) as session:
        authorize(session, manager)
        row = initiation(session, manager, identity, lock=True)
        authorize(session, manager)
        if (replay := _replay(session, row, manager, command)) is not None:
            return replay
        latest = _latest(session, row, command.expected_revision_id)
        _check_state(row, command)
        if extraction_source(session, row) != source or read_snapshot(latest) != current:
            raise ContractError("source_snapshot_mismatch")
        authorize(session, manager)
        result_id, result_no = current.id, current.revision_no
        if command.correction is not None:
            state = _REVIEW
            result_id, result_no = new_id, current.revision_no + 1
            session.execute(insert(ContractRevision).values(
                id=result_id, organization_id=row.organization_id, initiation_id=row.id, revision_no=result_no,
                source="manager_edit", created_by=manager.profile_id, schema_version=1,
                facts=snapshot.facts.model_dump(mode="json"), evidence=snapshot.evidence.model_dump(mode="json"),
            ))
        else:
            state = _CLARIFICATION if snapshot.facts.gates.planning_blocked else _PLANNING
        row.workflow_status, row.stage, row.pending_action = state
        row.updated_at = func.now()
        audit(session, row, manager, command.event, revision_id=result_id,
              request_key=command.request_key, request_digest=command.digest)
        return ReviewResult(result_id, result_no, *state)
