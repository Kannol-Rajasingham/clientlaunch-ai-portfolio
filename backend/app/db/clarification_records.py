"""Serialize question and reply history under the scoped initiation lock."""

from datetime import datetime
from hashlib import sha256
from json import dumps
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ValidationError
from sqlalchemy import func, insert, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.contract_analysis.clarification import ClarificationError, Question, Reply, ReplySource, apply_reply, questions
from app.contract_analysis.schemas import MAX_QUOTES, AnalysisSuccess
from app.db.authorization import ManagerContext
from app.db.communication_tables import clarifications
from app.db.contract_records import ContractError, RevisionSnapshot, audit, authorize, contract_transaction, initiation, read_snapshot, revision
from app.db.models import AuditEvent, ContractRevision, Initiation
from app.db.planning_records import _confirmed
from app.db.project_tables import projects

c = clarifications.c


class SavedQuestion(BaseModel):
    id: UUID
    contract_revision_id: UUID
    answer_revision_id: UUID | None
    supersedes_id: UUID | None
    question: Question
    state: Literal["open", "answered", "cancelled"]
    response: str | None
    response_source: ReplySource | None
    recorded_by: UUID | None
    recorded_at: datetime | None
    created_at: datetime


class ClarificationStatus(BaseModel):
    contract_revision_id: UUID
    can_record: bool
    questions: list[Question]
    history: list[SavedQuestion]
    stage: str


def communication_audit(session: Session, row: Initiation, actor: UUID | None, event: str, object_type: str,
                        object_id: UUID, *, result: str = "success", **details: str | int) -> None:
    session.execute(insert(AuditEvent).values(
        organization_id=row.organization_id, initiation_id=row.id, actor_kind="manager" if actor else "system",
        actor_profile_id=actor, event_type=event, result=result, object_type=object_type,
        object_id=object_id, details=details,
    ))


def scoped_questions(row: Initiation):
    return select(clarifications).where(c.organization_id == row.organization_id, c.initiation_id == row.id)


def _saved(data) -> SavedQuestion:
    try:
        # Only the server can assign the typed question and its contract scope.
        question = Question.model_validate_json(dumps(data["question"]))
        return SavedQuestion(**{**data, "question": question})
    except ValidationError:
        raise ContractError("invalid_snapshot") from None


def question_record(session: Session, row: Initiation, identity: UUID) -> SavedQuestion:
    data = session.execute(scoped_questions(row).where(c.id == identity)).mappings().one_or_none()
    if data is None:
        raise ContractError("clarification_not_found")
    return _saved(data)


def _before_first_reply(session: Session, row: Initiation, question: SavedQuestion) -> RevisionSnapshot:
    for _ in range(MAX_QUOTES):
        if question.supersedes_id is None:
            original = revision(session, row, question.contract_revision_id)
            if original is not None:
                return read_snapshot(original)
            break
        previous = question_record(session, row, question.supersedes_id)
        if (previous.answer_revision_id != question.contract_revision_id or previous.state != "answered"
                or previous.question != question.question):
            break
        question = previous
    raise ContractError("invalid_snapshot")


def _current(session: Session, row: Initiation, expected: UUID | None = None) -> RevisionSnapshot:
    record = revision(session, row)
    if record is None:
        raise ContractError("revision_not_found")
    if expected is not None and record.id != expected:
        raise ContractError("revision_changed" if revision(session, row, expected) else "revision_not_found")
    snapshot = read_snapshot(record)
    if snapshot.evidence.sow_version_id != row.sow_version_id:
        raise ContractError("source_snapshot_mismatch")
    return snapshot


def _eligible(session: Session, row: Initiation, snapshot: RevisionSnapshot) -> bool:
    return (
        row.advance_id is None and row.workflow_status in {"waiting", "ready", "failed"}
        and row.stage in {"clarification", "planning", "staffing", "validation", "proposal_review"}
        and _confirmed(session, row, snapshot.id)
        and session.scalar(select(projects.c.id).where(
            projects.c.organization_id == row.organization_id, projects.c.initiation_id == row.id,
        )) is None
    )


def clarification_status(engine: Engine, manager: ManagerContext, identity: UUID) -> ClarificationStatus:
    with contract_transaction(engine) as session:
        authorize(session, manager)
        row = initiation(session, manager, identity)
        snapshot = _current(session, row)
        history = session.execute(scoped_questions(row).order_by(c.created_at.desc(), c.id).limit(160)).mappings()
        return ClarificationStatus(contract_revision_id=snapshot.id, can_record=_eligible(session, row, snapshot),
                                   questions=questions(snapshot.facts), history=[_saved(item) for item in history],
                                   stage=row.stage)


def _create_question(session: Session, row: Initiation, actor: UUID, snapshot: RevisionSnapshot, question: Question,
                     previous: SavedQuestion | None = None) -> UUID:
    identity = uuid4()
    session.execute(insert(clarifications).values(
        id=identity, organization_id=row.organization_id, initiation_id=row.id, contract_revision_id=snapshot.id,
        supersedes_id=previous.id if previous else None, issue_key=question.key, question=question.model_dump(mode="json"),
    ))
    communication_audit(session, row, actor, "clarification_question_saved", "clarification", identity,
                        contract_revision_id=str(snapshot.id), issue_code=question.issue.code,
                        **({"supersedes_id": str(previous.id)} if previous else {}))
    return identity


def save_question(engine: Engine, manager: ManagerContext, identity: UUID, expected: UUID, key: str) -> SavedQuestion:
    with contract_transaction(engine) as session:
        authorize(session, manager)
        row = initiation(session, manager, identity, lock=True)
        authorize(session, manager)
        snapshot = _current(session, row, expected)
        if not _eligible(session, row, snapshot):
            raise ContractError("clarification_not_ready")
        match = next((item for item in questions(snapshot.facts) if item.key == key), None)
        if match is None:
            raise ContractError("clarification_changed")
        prior = session.execute(scoped_questions(row).where(
            c.contract_revision_id == snapshot.id, c.issue_key == key,
        )).mappings().one_or_none()
        if prior is not None:
            return _saved(prior)
        return question_record(session, row, _create_question(session, row, manager.profile_id, snapshot, match))


def record_reply(engine: Engine, manager: ManagerContext, identity: UUID, expected: UUID, question_id: UUID,
                 reply: Reply, request_key: UUID, *, correct: bool = False) -> SavedQuestion:
    digest = sha256(f"{expected}:{question_id}:{correct}:{reply.model_dump_json()}".encode()).hexdigest()
    with contract_transaction(engine) as session:
        authorize(session, manager)
        row = initiation(session, manager, identity, lock=True)
        authorize(session, manager)
        replay = session.scalar(select(AuditEvent).where(
            AuditEvent.organization_id == row.organization_id, AuditEvent.initiation_id == row.id,
            AuditEvent.actor_profile_id == manager.profile_id, AuditEvent.event_type == "clarification_reply_recorded",
            AuditEvent.details["request_key"].astext == str(request_key),
        ))
        if replay is not None:
            if replay.details.get("request_digest") != digest:
                raise ContractError("idempotency_conflict")
            return question_record(session, row, replay.object_id)

        snapshot = _current(session, row, expected)
        question = question_record(session, row, question_id)
        base = snapshot
        if not _eligible(session, row, snapshot):
            raise ContractError("clarification_not_ready")
        if correct:
            successor = session.scalar(scoped_questions(row).with_only_columns(c.id).where(c.supersedes_id == question.id))
            same = session.scalar(scoped_questions(row).with_only_columns(c.id).where(
                c.contract_revision_id == snapshot.id, c.issue_key == question.question.key,
            ))
            if successor or same or question.state != "answered" or question.answer_revision_id != snapshot.id:
                raise ContractError("clarification_changed")
            base = _before_first_reply(session, row, question)
            question_id = _create_question(session, row, manager.profile_id, snapshot, question.question, question)
        elif question.state != "open" or question.contract_revision_id != snapshot.id:
            raise ContractError("clarification_changed")

        try:
            if any(ord(char) < 32 and char not in "\r\n\t" for char in reply.response):
                raise ClarificationError("clarification_value_unsupported")
            recorded = session.scalar(select(func.clock_timestamp()))
            amended = apply_reply(AnalysisSuccess(facts=base.facts, evidence=snapshot.evidence), question.question,
                                  reply, question_id, manager.profile_id, recorded)
        except ClarificationError as error:
            raise ContractError(str(error)) from None
        new_id = uuid4()
        session.execute(insert(ContractRevision).values(
            id=new_id, organization_id=row.organization_id, initiation_id=row.id, revision_no=snapshot.revision_no + 1,
            source="clarification", created_by=manager.profile_id, schema_version=1,
            facts=amended.facts.model_dump(mode="json"), evidence=amended.evidence.model_dump(mode="json"),
        ))
        session.execute(update(clarifications).where(
            c.organization_id == row.organization_id, c.initiation_id == row.id, c.id == question_id, c.state == "open",
        ).values(state="answered", answer_revision_id=new_id, response=reply.response, response_source=reply.source,
                 recorded_by=manager.profile_id, recorded_at=recorded))
        session.execute(update(clarifications).where(
            c.organization_id == row.organization_id, c.initiation_id == row.id,
            c.contract_revision_id == snapshot.id, c.state == "open",
        ).values(state="cancelled"))
        row.workflow_status, row.stage, row.pending_action = (
            ("waiting", "clarification", "clarification") if amended.facts.gates.approval_blocked
            else ("ready", "planning", None)
        )
        row.last_error_code = None
        row.updated_at = func.now()
        audit(session, row, manager, "contract_confirmed", revision_id=new_id)
        communication_audit(session, row, manager.profile_id, "clarification_reply_recorded", "clarification", question_id,
                            previous_revision_id=str(snapshot.id), contract_revision_id=str(new_id), stage=row.stage,
                            response_source=reply.source, request_key=str(request_key), request_digest=digest)
        return question_record(session, row, question_id)
