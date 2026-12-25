"""Read exact communication sources and persist immutable drafts."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Uuid, cast, insert, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.communication import EMAIL_FORMAT_VERSION, OnboardingReport, Presentation, Purpose, onboarding_report, render_email
from app.db.authorization import ManagerContext
from app.db.clarification_records import _current, communication_audit, question_record, scoped_questions
from app.db.clarification_records import SavedQuestion
from app.db.communication_tables import clarifications, email_deliveries, email_drafts
from app.db.contract_records import ContractError, RevisionSnapshot, authorize, contract_transaction, initiation, read_snapshot
from app.db.models import AuditEvent, Client, ContractRevision, Initiation, Organization, ProposalRevision
from app.db.project_records import ProjectDetail, read_project
from app.db.project_tables import approvals, projects
from app.integrations.brevo import BrevoValidationError, _mailbox

drafts, deliveries = email_drafts.c, email_deliveries.c
Decision = Literal["approve", "skip"]
DeliveryState = Literal["pending", "dispatching", "provider_accepted", "delivered", "failed", "uncertain"]


class StoredPresentation(Presentation):
    # Old drafts omitted the version. Keep their renderer and the public selection shape.
    format_version: Literal[1, 2] = Field(default=1, exclude=True)


class EmailDraft(BaseModel):
    id: UUID
    contract_revision_id: UUID
    clarification_id: UUID | None
    project_id: UUID | None
    purpose: Purpose
    slot_key: str
    revision_no: int
    recipient: str
    subject: str
    body: str
    selection: StoredPresentation
    created_at: datetime
    decision: Decision | None = None

    @field_validator("selection", mode="before")
    @classmethod
    def _accept_presentation(cls, value: object) -> object:
        if isinstance(value, Presentation) and not isinstance(value, StoredPresentation):
            return value.model_dump()
        return value


class EmailDelivery(BaseModel):
    id: UUID
    draft_id: UUID
    approval_id: UUID
    slot_key: str
    status: DeliveryState
    dispatch_claimed_at: datetime | None
    provider_message_id: str | None
    accepted_at: datetime | None
    delivered_at: datetime | None
    last_error_code: str | None
    updated_at: datetime


class DeliveryEvent(BaseModel):
    id: UUID
    delivery_id: UUID
    draft_id: UUID
    event: str
    status: str | None
    evidence: str | None
    created_at: datetime


class Slot(BaseModel):
    key: str
    purpose: Purpose
    clarification_id: UUID | None = None
    question: str | None = None
    latest_draft_id: UUID | None = None


class CommunicationStatus(BaseModel):
    contract_revision_id: UUID
    project_id: UUID | None
    recipient: str | None
    drafting_available: bool
    slots: list[Slot]
    drafts: list[EmailDraft]
    deliveries: list[EmailDelivery]
    delivery_events: list[DeliveryEvent]
    history_offset: int
    has_more: bool


@dataclass(frozen=True)
class Source:
    contract: RevisionSnapshot
    contact: tuple[str, str]
    organization_name: str
    project: ProjectDetail | None = None
    question: SavedQuestion | None = None


def scope(statement, columns, row: Initiation):
    return statement.where(columns.organization_id == row.organization_id, columns.initiation_id == row.id)


def _contact(session: Session, row: Initiation) -> tuple[str, str] | None:
    client = session.execute(select(Client.contact_name, Client.contact_email).where(
        Client.organization_id == row.organization_id, Client.id == row.client_id, Client.is_active.is_(True),
        Client.contact_verified_at.is_not(None),
    )).one_or_none()
    if client is None or not client.contact_name or not client.contact_name.strip():
        return None
    try:
        return client.contact_name, _mailbox(client.contact_email, "Verified client contact")
    except BrevoValidationError:
        return None


def _project_id(session: Session, row: Initiation) -> UUID | None:
    return session.scalar(scope(select(projects.c.id), projects.c, row))


def _project_contract(session: Session, org: UUID, identity: UUID) -> tuple[ProjectDetail, RevisionSnapshot]:
    project = read_project(session, org, identity)
    target = session.scalar(select(ProposalRevision).where(
        ProposalRevision.organization_id == org, ProposalRevision.initiation_id == project.initiation_id,
        ProposalRevision.id == project.proposal_revision_id, ProposalRevision.schema_version == 2,
    ))
    record = session.scalar(select(ContractRevision).where(
        ContractRevision.organization_id == org, ContractRevision.initiation_id == project.initiation_id,
        ContractRevision.id == (target.contract_revision_id if target else None),
    ))
    if record is None:
        raise ContractError("source_snapshot_mismatch")
    return project, read_snapshot(record)


def get_report_source(engine: Engine, manager: ManagerContext, identity: UUID) -> tuple[ProjectDetail, RevisionSnapshot]:
    with contract_transaction(engine) as session:
        authorize(session, manager)
        return _project_contract(session, manager.organization_id, identity)


def slot_key(purpose: Purpose, question_id: UUID | None) -> str:
    if (purpose == "clarification") != (question_id is not None):
        raise ContractError("communication_not_ready")
    return f"clarification:{question_id}" if question_id else purpose


def email_source(session: Session, row: Initiation, expected: UUID, purpose: Purpose, question_id: UUID | None) -> Source:
    slot_key(purpose, question_id)
    current = _current(session, row, expected)
    if question_id is not None:
        saved = question_record(session, row, question_id)
        if (saved.state != "open" or saved.contract_revision_id != current.id or row.advance_id is not None
                or row.workflow_status not in {"ready", "failed", "waiting"} or _project_id(session, row) is not None):
            raise ContractError("clarification_changed")
        project = None
    else:
        project_id = _project_id(session, row)
        if project_id is None:
            raise ContractError("communication_not_ready")
        project, contract = _project_contract(session, row.organization_id, project_id)
        if contract != current:
            raise ContractError("source_snapshot_mismatch")
        saved = None
    contact = _contact(session, row)
    if contact is None:
        raise ContractError("email_contact_unavailable")
    organization_name = session.scalar(select(Organization.name).where(
        Organization.id == row.organization_id, Organization.is_active.is_(True),
    ))
    if organization_name is None:
        raise ContractError("communication_not_ready")
    return Source(current, contact, organization_name, project=project, question=saved)


def _draft_query(row: Initiation):
    return scope(select(email_drafts, approvals.c.decision).outerjoin(approvals, (
        (approvals.c.organization_id == drafts.organization_id) & (approvals.c.initiation_id == drafts.initiation_id)
        & (approvals.c.email_draft_id == drafts.id)
    )), drafts, row)


def draft_by_id(session: Session, row: Initiation, draft_id: UUID) -> EmailDraft:
    value = session.execute(_draft_query(row).where(drafts.id == draft_id)).mappings().one_or_none()
    if value is None:
        raise ContractError("email_draft_not_found")
    return EmailDraft.model_validate(value)


def latest_draft(session: Session, row: Initiation, slot: str) -> EmailDraft | None:
    value = session.execute(_draft_query(row).where(drafts.slot_key == slot)
                            .order_by(drafts.revision_no.desc()).limit(1)).mappings().one_or_none()
    return EmailDraft.model_validate(value) if value is not None else None


def delivery_record(session: Session, row: Initiation, slot: str):
    return session.execute(scope(select(email_deliveries), deliveries, row)
                           .where(deliveries.slot_key == slot)).mappings().one_or_none()


def _draft_source(session: Session, row: Initiation, expected: UUID, purpose: Purpose, question_id: UUID | None,
                  previous: UUID | None) -> tuple[Source, EmailDraft | None, str]:
    key = slot_key(purpose, question_id)
    latest = latest_draft(session, row, key)
    if (latest.id if latest else None) != previous:
        raise ContractError("email_draft_changed")
    intent = delivery_record(session, row, key)
    if intent is not None and intent["status"] != "pending":
        raise ContractError("email_already_claimed")
    return email_source(session, row, expected, purpose, question_id), latest, key


def get_draft_source(engine: Engine, manager: ManagerContext, identity: UUID, expected: UUID, purpose: Purpose,
                     question_id: UUID | None, previous: UUID | None) -> Source:
    with contract_transaction(engine) as session:
        authorize(session, manager)
        row = initiation(session, manager, identity)
        return _draft_source(session, row, expected, purpose, question_id, previous)[0]


def save_draft(engine: Engine, manager: ManagerContext, identity: UUID, expected: UUID, purpose: Purpose,
               question_id: UUID | None, previous: UUID | None, selection: Presentation, *,
               reviewed_source: Source | None = None) -> EmailDraft:
    with contract_transaction(engine) as session:
        authorize(session, manager)
        row = initiation(session, manager, identity, lock=True)
        authorize(session, manager)
        source, latest, key = _draft_source(session, row, expected, purpose, question_id, previous)
        if reviewed_source is not None and reviewed_source != source:
            raise ContractError("source_snapshot_mismatch")
        project = source.project
        report = onboarding_report(project, source.contract, selection) if project else None
        message = render_email(purpose, source.contact[0], selection, report=report, contract=source.contract,
                               question=source.question.question if source.question else None,
                               organization_name=source.organization_name, format_version=EMAIL_FORMAT_VERSION)
        draft_id = uuid4()
        session.execute(insert(email_drafts).values(
            id=draft_id, organization_id=row.organization_id, initiation_id=row.id, contract_revision_id=source.contract.id,
            clarification_id=question_id, project_id=project.id if project else None, created_by=manager.profile_id,
            purpose=purpose, slot_key=key, revision_no=latest.revision_no + 1 if latest else 1,
            recipient=source.contact[1], subject=message.subject, body=message.body,
            selection={**selection.model_dump(mode="json"), "format_version": EMAIL_FORMAT_VERSION},
        ))
        communication_audit(session, row, manager.profile_id, "email_draft_saved", "email_draft", draft_id,
                            contract_revision_id=str(source.contract.id), purpose=purpose,
                            origin="communication_agent" if reviewed_source is not None else "manager")
        return draft_by_id(session, row, draft_id)


def communication_status(engine: Engine, manager: ManagerContext, identity: UUID, *, offset: int,
                         can_generate: bool) -> CommunicationStatus:
    with contract_transaction(engine) as session:
        authorize(session, manager)
        row = initiation(session, manager, identity)
        current = _current(session, row)
        contact, project_id = _contact(session, row), _project_id(session, row)
        slots: list[Slot] = []
        if project_id is not None:
            slots.extend([Slot(key="project_confirmation", purpose="project_confirmation"), Slot(key="kickoff", purpose="kickoff")])
        elif row.advance_id is None and row.workflow_status in {"ready", "failed", "waiting"}:
            for question in session.execute(scoped_questions(row).where(
                clarifications.c.contract_revision_id == current.id, clarifications.c.state == "open",
            )).mappings():
                identity = question["id"]
                slots.append(Slot(key=slot_key("clarification", identity), purpose="clarification", clarification_id=identity,
                                  question=question["question"]["question"]))
        for slot in slots:
            latest = latest_draft(session, row, slot.key)
            slot.latest_draft_id = latest.id if latest else None
        page = session.execute(_draft_query(row).order_by(drafts.created_at.desc(), drafts.id).offset(offset).limit(21)).mappings().all()
        intents = session.execute(scope(select(email_deliveries), deliveries, row)
                                  .where(deliveries.slot_key.in_({item["slot_key"] for item in page[:20]}))
                                  .order_by(deliveries.created_at.desc(), deliveries.id)).mappings().all()
        event_draft_id = AuditEvent.details["draft_id"].astext
        events = session.execute(select(
            AuditEvent.id, AuditEvent.object_id.label("delivery_id"), AuditEvent.event_type.label("event"),
            cast(event_draft_id, Uuid).label("draft_id"),
            AuditEvent.details["status"].astext.label("status"), AuditEvent.details["evidence"].astext.label("evidence"),
            AuditEvent.created_at,
        ).where(AuditEvent.organization_id == row.organization_id, AuditEvent.initiation_id == row.id,
                AuditEvent.object_type == "email_delivery", AuditEvent.object_id.in_([item["id"] for item in intents]),
                event_draft_id.in_([str(item["id"]) for item in page[:20]]),
                AuditEvent.event_type.in_(("email_intent_rebound", "email_dispatch_blocked", "email_dispatch_claimed",
                                           "email_provider_outcome", "email_late_outcome", "email_delivery_reconciled")))
          .order_by(AuditEvent.created_at.desc(), AuditEvent.id).limit(100)).mappings()
        return CommunicationStatus(
            contract_revision_id=current.id, project_id=project_id, recipient=contact[1] if contact else None,
            drafting_available=bool(contact and can_generate), slots=slots, drafts=[EmailDraft.model_validate(item) for item in page[:20]],
            deliveries=[EmailDelivery.model_validate(item) for item in intents],
            delivery_events=[DeliveryEvent.model_validate(item) for item in events], history_offset=offset, has_more=len(page) > 20,
        )
