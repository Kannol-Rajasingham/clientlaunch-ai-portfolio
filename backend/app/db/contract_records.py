"""Scoped contract persistence queries and initiation commands."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from json import dumps
from typing import Literal
from uuid import UUID, uuid5

from pydantic import ValidationError
from sqlalchemy import func, insert, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.contract_analysis.provider_errors import ProviderErrorDetails
from app.contract_analysis.schemas import ContractEvidenceV1, ContractFactsV1, ManagerInputsV1
from app.db.authorization import ManagerContext, resolve_manager_context
from app.db.models import AuditEvent, Client, ContractRevision, Document, DocumentVersion, Initiation
from app.integrations.document_storage import BUCKET, ObjectIdentity
from app.integrations.supabase_auth import AuthenticatedIdentity

_INITIATION_NAMESPACE = UUID("7f58510c-aeda-42fe-bd9d-5c38587fbc9d")


class ContractError(Exception):
    """A safe service failure code."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class ExtractionSource:
    identity: ObjectIdentity
    sha256: str
    byte_size: int
    page_count: int
    inputs: ManagerInputsV1 = field(repr=False)


@dataclass(frozen=True, slots=True)
class RevisionSnapshot:
    id: UUID
    revision_no: int
    facts: ContractFactsV1 = field(repr=False)
    evidence: ContractEvidenceV1 = field(repr=False)


def bound_transaction(session: Session) -> None:
    session.execute(text("SET LOCAL statement_timeout TO '5s'"))
    session.execute(text("SET LOCAL lock_timeout TO '3s'"))


@contextmanager
def contract_transaction(engine: Engine) -> Iterator[Session]:
    try:
        with Session(engine, expire_on_commit=False) as session, session.begin():
            session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            bound_transaction(session)
            yield session
    except SQLAlchemyError:
        raise ContractError("database_unavailable") from None


def authorize(session: Session, manager: ManagerContext) -> None:
    active = resolve_manager_context(session, AuthenticatedIdentity(manager.auth_user_id))
    if active is None or (active.profile_id, active.organization_id) != (manager.profile_id, manager.organization_id):
        raise ContractError("application_access_denied")


def initiation(session: Session, manager: ManagerContext, identity: UUID, *, lock: bool = False) -> Initiation:
    statement = select(Initiation).where(Initiation.organization_id == manager.organization_id, Initiation.id == identity)
    if lock:
        statement = statement.with_for_update(of=Initiation)
    row = session.scalar(statement)
    if row is None:
        raise ContractError("initiation_not_found")
    return row


def revision(session: Session, row: Initiation, identity: UUID | None = None) -> ContractRevision | None:
    statement = select(ContractRevision).where(
        ContractRevision.organization_id == row.organization_id, ContractRevision.initiation_id == row.id,
    )
    if identity is not None:
        statement = statement.where(ContractRevision.id == identity)
    return session.scalar(statement.order_by(ContractRevision.revision_no.desc()).limit(1))


def extraction_source(session: Session, row: Initiation) -> ExtractionSource:
    client = session.scalar(select(Client.name).where(
        Client.organization_id == row.organization_id, Client.id == row.client_id, Client.is_active,
    ))
    if client is None:
        raise ContractError("client_not_found")
    eligible = select(DocumentVersion).join(Document, (
        (Document.id == DocumentVersion.document_id)
        & (Document.organization_id == DocumentVersion.organization_id)
        & (Document.kind == DocumentVersion.kind)
    )).where(
        DocumentVersion.organization_id == row.organization_id, DocumentVersion.id == row.sow_version_id,
        DocumentVersion.kind == "sow", DocumentVersion.status == "parsed", Document.archived_at.is_(None),
    )
    document_id = session.scalar(eligible.with_only_columns(DocumentVersion.document_id))
    if document_id is None:
        raise ContractError("sow_not_eligible")
    # Match the existing document writer's lock and re-read the exact eligible version.
    session.execute(select(func.pg_catalog.pg_advisory_xact_lock(func.pg_catalog.hashtextextended(
        f"clientlaunch-sow:{row.organization_id}:{document_id}", 0,
    ))))
    version = session.scalar(eligible.where(DocumentVersion.document_id == document_id))
    identity = ObjectIdentity(row.organization_id, document_id, row.sow_version_id)
    if version is None or version.page_count is None or (version.bucket, version.object_key) != (BUCKET, identity.key):
        raise ContractError("sow_not_eligible")
    try:
        inputs = ManagerInputsV1(client_name=client, commencement=row.requested_start, deadline=row.requested_deadline)
    except ValidationError:
        raise ContractError("invalid_manager_inputs") from None
    return ExtractionSource(identity, version.sha256, version.byte_size, version.page_count, inputs)


def audit(session: Session, row: Initiation, manager: ManagerContext, event: Literal[
    "initiation_created", "extraction_claimed", "extraction_recovered", "extraction_completed",
    "extraction_failed", "extraction_recovery_exhausted", "contract_corrected", "contract_confirmed",
], *, advance_id: UUID | None = None, revision_id: UUID | None = None, error_code: str | None = None,
          request_key: UUID | None = None, request_digest: str | None = None,
          provider_error: ProviderErrorDetails | None = None) -> None:
    details: dict[str, object] = {}
    if advance_id is not None:
        details.update(advance_id=str(advance_id), attempt=row.advance_attempts)
    if error_code is not None:
        details["error_code"] = error_code
    if provider_error is not None:
        details["provider_failure"] = provider_error.audit_fields("extraction")
    if request_key is not None and request_digest is not None:
        details.update(request_key=str(request_key), request_digest=request_digest, stage=row.stage)
    session.execute(insert(AuditEvent).values(
        organization_id=row.organization_id, initiation_id=row.id, actor_kind="manager", actor_profile_id=manager.profile_id,
        event_type=event, object_type="contract_revision" if revision_id is not None else "initiation",
        object_id=revision_id if revision_id is not None else row.id,
        result="failed" if error_code is not None else "success", details=details,
    ))


def read_snapshot(record: ContractRevision) -> RevisionSnapshot:
    try:
        if record.schema_version != 1:
            raise ContractError("invalid_snapshot")
        return RevisionSnapshot(record.id, record.revision_no, ContractFactsV1.model_validate_json(dumps(record.facts)),
                                ContractEvidenceV1.model_validate_json(dumps(record.evidence)))
    except ValidationError:
        raise ContractError("invalid_snapshot") from None


class ContractRecords:
    def __init__(self, engine: Engine, manager: ManagerContext) -> None:
        self._engine = engine
        self._manager = manager

    def create(self, nonce: UUID, client_id: UUID, sow_version_id: UUID, *,
               requested_start: date | None = None, requested_deadline: date | None = None) -> Initiation:
        row, _ = self.create_with_status(nonce, client_id, sow_version_id,
                                         requested_start=requested_start, requested_deadline=requested_deadline)
        return row

    def create_with_status(self, nonce: UUID, client_id: UUID, sow_version_id: UUID, *,
                           requested_start: date | None = None, requested_deadline: date | None = None
                           ) -> tuple[Initiation, bool]:
        if any(not isinstance(value, UUID) or not value.int for value in (nonce, client_id, sow_version_id)):
            raise ContractError("invalid_initiation_input")
        if (any(value is not None and type(value) is not date for value in (requested_start, requested_deadline))
                or requested_start is not None and requested_deadline is not None and requested_start > requested_deadline):
            raise ContractError("invalid_initiation_input")
        manager = self._manager
        identity = uuid5(_INITIATION_NAMESPACE, f"{manager.organization_id}:{manager.profile_id}:{nonce}")
        with contract_transaction(self._engine) as session:
            session.execute(select(func.pg_catalog.pg_advisory_xact_lock(func.pg_catalog.hashtextextended(
                f"clientlaunch-initiation:{identity}", 0,
            ))))
            authorize(session, manager)
            row = session.scalar(select(Initiation).where(
                Initiation.organization_id == manager.organization_id, Initiation.id == identity,
            ))
            if row is not None:
                if (row.created_by, row.client_id, row.sow_version_id, row.requested_start, row.requested_deadline) != (
                    manager.profile_id, client_id, sow_version_id, requested_start, requested_deadline,
                ):
                    raise ContractError("idempotency_conflict")
                return row, False
            row = Initiation(id=identity, organization_id=manager.organization_id, client_id=client_id,
                             sow_version_id=sow_version_id, created_by=manager.profile_id,
                             requested_start=requested_start, requested_deadline=requested_deadline)
            extraction_source(session, row)
            authorize(session, manager)
            row = session.scalars(insert(Initiation).values(
                id=identity, organization_id=manager.organization_id, client_id=client_id,
                sow_version_id=sow_version_id, created_by=manager.profile_id,
                requested_start=requested_start, requested_deadline=requested_deadline,
            ).returning(Initiation)).one()
            audit(session, row, manager, "initiation_created")
            return row, True

    def get(self, identity: UUID) -> Initiation:
        with contract_transaction(self._engine) as session:
            authorize(session, self._manager)
            return initiation(session, self._manager, identity)

    def list(self, limit: int, offset: int) -> tuple[list[Initiation], bool]:
        with contract_transaction(self._engine) as session:
            authorize(session, self._manager)
            rows = list(session.scalars(select(Initiation).where(
                Initiation.organization_id == self._manager.organization_id,
            ).order_by(Initiation.created_at.desc(), Initiation.id).offset(offset).limit(limit + 1)))
            return rows[:limit], len(rows) > limit

    def get_status(self, identity: UUID) -> tuple[Initiation, UUID | None]:
        with contract_transaction(self._engine) as session:
            authorize(session, self._manager)
            latest = select(ContractRevision.id).where(
                ContractRevision.organization_id == Initiation.organization_id,
                ContractRevision.initiation_id == Initiation.id,
            ).order_by(ContractRevision.revision_no.desc()).limit(1).scalar_subquery()
            row = session.execute(select(Initiation, latest).where(
                Initiation.organization_id == self._manager.organization_id, Initiation.id == identity,
            )).one_or_none()
            if row is None:
                raise ContractError("initiation_not_found")
            return row[0], row[1]

    def get_revision(self, identity: UUID, revision_id: UUID | None = None) -> RevisionSnapshot | None:
        with contract_transaction(self._engine) as session:
            authorize(session, self._manager)
            record = revision(session, initiation(session, self._manager, identity), revision_id)
            if record is None:
                if revision_id is not None:
                    raise ContractError("revision_not_found")
                return None
            return read_snapshot(record)

    def list_revisions(self, identity: UUID, limit: int, offset: int) -> tuple[list[tuple[UUID, int, str, datetime]], bool]:
        with contract_transaction(self._engine) as session:
            authorize(session, self._manager)
            row = initiation(session, self._manager, identity)
            records = session.execute(select(
                ContractRevision.id, ContractRevision.revision_no, ContractRevision.source, ContractRevision.created_at,
            ).where(
                ContractRevision.organization_id == row.organization_id, ContractRevision.initiation_id == row.id,
            ).order_by(ContractRevision.revision_no.desc()).offset(offset).limit(limit + 1)).tuples().all()
            return list(records[:limit]), len(records) > limit
