from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import Select, func, insert, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.db.authorization import ManagerContext, resolve_manager_context
from app.db.models import AuditEvent, Document, DocumentVersion
from app.db.session import RuntimeDatabase
from app.integrations.database import DatabaseConfigurationError
from app.integrations.document_storage import BUCKET, ObjectIdentity
from app.integrations.supabase_auth import AuthenticatedIdentity
from app.pdf_parser import PdfErrorCode

CLAIM_TIMEOUT = timedelta(minutes=2)
RECOVERY_WINDOW = timedelta(days=1)
_ERROR_CODES = {code.value for code in PdfErrorCode}


class DocumentError(Exception):
    def __init__(self, status: int, code: str) -> None:
        self.status = status
        self.code = code
        super().__init__(code)


class DocumentSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    kind: Literal["sow", "knowledge"]
    title: str
    created_at: datetime


class VersionSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    version_no: int
    byte_size: int
    page_count: int | None
    status: Literal["uploaded", "processing", "parsed", "indexed", "failed"]
    error_code: str | None
    created_at: datetime
    updated_at: datetime

    @field_validator("error_code")
    @classmethod
    def safe_error(cls, code: str | None) -> str | None:
        return code if code is None or code in _ERROR_CODES else "processing_failed"


class UploadResult(BaseModel):
    document_id: UUID
    version: VersionSummary


@dataclass(frozen=True, slots=True)
class UploadIdentity:
    object: ObjectIdentity
    title: str | None
    sha256: str
    byte_size: int


class DocumentRecords:
    kind = "sow"
    version_type = VersionSummary

    def __init__(self, database: RuntimeDatabase, manager: ManagerContext) -> None:
        self._database = database
        self.manager = manager

    def _sessions(self) -> sessionmaker[Session]:
        return self._database.session_factory()

    @contextmanager
    def _transaction(self, document_id: UUID | None = None) -> Iterator[Session]:
        try:
            with self._sessions().begin() as session:
                session.execute(text("SET LOCAL statement_timeout TO '5s'"))
                if document_id is not None:
                    session.execute(text("SET LOCAL lock_timeout TO '3s'"))
                    # All document writes take this transaction-scoped lock before touching the version.
                    # It serializes numbering even before the parent exists and needs no parent UPDATE grant.
                    session.execute(select(func.pg_catalog.pg_advisory_xact_lock(
                        func.pg_catalog.hashtextextended(
                            f"clientlaunch-{self.kind}:{self.manager.organization_id}:{document_id}", 0,
                        )
                    )))
                yield session
        except (DatabaseConfigurationError, SQLAlchemyError):
            raise DocumentError(503, "database_unavailable") from None

    def _authorize(self, session: Session) -> None:
        manager = resolve_manager_context(session, AuthenticatedIdentity(self.manager.auth_user_id))
        if manager is None or (manager.profile_id, manager.organization_id) != (
            self.manager.profile_id, self.manager.organization_id
        ):
            raise DocumentError(403, "application_access_denied")

    def _documents(self) -> Select[tuple[Document]]:
        return select(Document).where(
            Document.organization_id == self.manager.organization_id,
            Document.kind == self.kind, Document.archived_at.is_(None),
        )

    def _versions(self, document_id: UUID) -> Select[tuple[DocumentVersion]]:
        return select(DocumentVersion).where(
            DocumentVersion.organization_id == self.manager.organization_id,
            DocumentVersion.document_id == document_id,
            DocumentVersion.kind == self.kind,
        )

    def _document(self, session: Session, document_id: UUID) -> Document:
        document = session.scalar(self._documents().where(Document.id == document_id))
        if document is None:
            raise DocumentError(404, "document_not_found")
        return document

    def list_documents(self, limit: int, offset: int) -> list[DocumentSummary]:
        with self._transaction() as session:
            rows = session.scalars(self._documents().order_by(Document.created_at.desc(), Document.id)
                                   .limit(limit).offset(offset))
            return [DocumentSummary.model_validate(row) for row in rows]

    def detail(self, document_id: UUID, limit: int, offset: int) -> tuple[DocumentSummary, list[VersionSummary]]:
        with self._transaction() as session:
            document = self._document(session, document_id)
            rows = session.scalars(self._versions(document_id).order_by(DocumentVersion.version_no.desc())
                                   .limit(limit).offset(offset))
            return DocumentSummary.model_validate(document), [self.version_type.model_validate(row) for row in rows]

    def _existing(self, session: Session, upload: UploadIdentity) -> tuple[Document | None, DocumentVersion | None]:
        identity = upload.object
        if identity.organization_id != self.manager.organization_id:
            raise DocumentError(404, "document_not_found")
        if upload.title is None:
            document = self._document(session, identity.document_id)
        else:
            document = session.scalar(self._documents().where(Document.id == identity.document_id))
            if document is not None and (document.title != upload.title or document.created_by != self.manager.profile_id):
                raise DocumentError(409, "idempotency_conflict")
        version = session.scalar(self._versions(identity.document_id).where(DocumentVersion.id == identity.version_id))
        if version is not None and (document is None or (
            version.sha256, version.byte_size, version.bucket, version.object_key
        ) != (upload.sha256, upload.byte_size, BUCKET, identity.key)):
            raise DocumentError(409, "idempotency_conflict")
        return document, version

    def lookup(self, upload: UploadIdentity) -> VersionSummary | None:
        with self._transaction() as session:
            self._authorize(session)
            _, row = self._existing(session, upload)
            return self.version_type.model_validate(row) if row is not None else None

    def _embedding_fields(self) -> dict[str, str | int]:
        return {}

    def link(self, upload: UploadIdentity) -> tuple[VersionSummary, bool]:
        identity = upload.object
        with self._transaction(identity.document_id) as session:
            self._authorize(session)
            document, version = self._existing(session, upload)
            if version is not None:
                return self.version_type.model_validate(version), False
            if document is None:
                session.execute(insert(Document).values(
                    id=identity.document_id, organization_id=self.manager.organization_id,
                    kind=self.kind, title=upload.title, created_by=self.manager.profile_id,
                ))
            number = session.scalar(
                self._versions(identity.document_id).with_only_columns(func.max(DocumentVersion.version_no))
            )
            version = session.scalars(insert(DocumentVersion).values(
                id=identity.version_id, organization_id=self.manager.organization_id, document_id=identity.document_id,
                kind=self.kind, version_no=(number or 0) + 1, bucket=BUCKET, object_key=identity.key,
                sha256=upload.sha256, byte_size=upload.byte_size,
                **self._embedding_fields(),
            ).returning(DocumentVersion)).one()
            if self.kind == "knowledge":
                session.execute(insert(AuditEvent).values(
                    organization_id=self.manager.organization_id, actor_kind="manager",
                    actor_profile_id=self.manager.profile_id, event_type="knowledge_version_linked",
                    object_type="document_version", object_id=version.id, result="success", details={},
                ))
            return self.version_type.model_validate(version), True

    def claim(self, identity: ObjectIdentity, token: UUID) -> tuple[VersionSummary, bool]:
        with self._transaction(identity.document_id) as session:
            self._authorize(session)
            row = self._processing_row(session, identity)
            if row.status == "processing":
                now = session.scalar(select(func.now()))
                if now - row.updated_at < CLAIM_TIMEOUT:
                    return VersionSummary.model_validate(row), False
                if now - row.created_at > RECOVERY_WINDOW:
                    raise DocumentError(409, "processing_recovery_expired")
            elif row.status != "uploaded":
                return VersionSummary.model_validate(row), False
            row.status, row.processing_token = "processing", token
            row.updated_at = session.scalar(select(func.now()))
            session.flush()
            return VersionSummary.model_validate(row), True

    def _processing_row(self, session: Session, identity: ObjectIdentity) -> DocumentVersion:
        if identity.organization_id != self.manager.organization_id:
            raise DocumentError(404, "document_not_found")
        self._document(session, identity.document_id)
        row = session.scalar(self._versions(identity.document_id).where(DocumentVersion.id == identity.version_id))
        if row is None:
            raise DocumentError(404, "document_not_found")
        return row

    def finalize(self, identity: ObjectIdentity, token: UUID, pages: int | None,
                 error: PdfErrorCode | None) -> VersionSummary:
        return self._finish_claim(identity, token, "failed" if error else "parsed", pages, error)

    def release_claim(self, identity: ObjectIdentity, token: UUID) -> None:
        self._finish_claim(identity, token, "uploaded")

    def _finish_claim(self, identity: ObjectIdentity, token: UUID, status: Literal["uploaded", "parsed", "failed"],
                      pages: int | None = None, error: PdfErrorCode | None = None) -> VersionSummary:
        with self._transaction(identity.document_id) as session:
            self._authorize(session)
            if identity.organization_id != self.manager.organization_id:
                raise DocumentError(404, "document_not_found")
            self._document(session, identity.document_id)
            statement = update(DocumentVersion).where(
                DocumentVersion.id == identity.version_id,
                DocumentVersion.organization_id == self.manager.organization_id,
                DocumentVersion.document_id == identity.document_id,
                DocumentVersion.kind == "sow",
                DocumentVersion.status == "processing",
                DocumentVersion.processing_token == token,
            ).values(status=status, processing_token=None, updated_at=func.now())
            if status != "uploaded":
                statement = statement.values(page_count=pages, error_code=error.value if error else None)
            row = session.scalars(statement.returning(DocumentVersion)).one_or_none()
            if row is None:
                raise DocumentError(409, "processing_claim_lost")
            return VersionSummary.model_validate(row)
