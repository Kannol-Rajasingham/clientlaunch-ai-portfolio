"""Private knowledge placement, publication, and exact cosine retrieval."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from json import dumps
from typing import Literal
from uuid import UUID, uuid4

from pydantic import computed_field, field_validator
from sqlalchemy import Text, bindparam, cast, exists, func, insert, select
from sqlalchemy.orm import Session

from app.db.document_records import DocumentError, DocumentRecords, DocumentSummary, VersionSummary
from app.db.models import AuditEvent, Document, DocumentChunk, DocumentVersion, Vector384
from app.integrations.document_storage import BUCKET, ObjectIdentity
from app.knowledge import (
    EMBEDDING_DIMENSIONS, EMBEDDING_FORMAT, EMBEDDING_MODEL, MAX_RESULTS, Chunk, KnowledgeHit, KnowledgePassage,
    validate_vector,
)
from app.pdf_parser import PdfErrorCode

INDEX_CLAIM_TIMEOUT = timedelta(minutes=4)
INDEX_ERRORS = {error.value for error in PdfErrorCode} | {
    "too_many_knowledge_chunks", "invalid_embedding", "embedding_unavailable", "source_integrity_failed",
    "source_unavailable", "knowledge_version_changed", "processing_failed",
}
PROFILE = (EMBEDDING_MODEL, EMBEDDING_DIMENSIONS, EMBEDDING_FORMAT)


class KnowledgeVersion(VersionSummary):
    status: Literal["uploaded", "processing", "indexed", "failed"]
    is_active: bool

    @computed_field
    @property
    def recovery_available(self) -> bool:
        return self.status == "processing" and datetime.now(UTC) - self.updated_at >= INDEX_CLAIM_TIMEOUT

    @field_validator("error_code")
    @classmethod
    def safe_error(cls, code: str | None) -> str | None:
        return code if code is None or code in INDEX_ERRORS else "processing_failed"


@dataclass(frozen=True, slots=True)
class IndexClaim:
    object: ObjectIdentity
    token: UUID
    active_id: UUID | None
    title: str
    byte_size: int
    sha256: str


def _vector(value: list[float]):
    return cast(bindparam(None, dumps(validate_vector(value), allow_nan=False), type_=Text()), Vector384())


class KnowledgeRecords(DocumentRecords):
    kind = "knowledge"
    version_type = KnowledgeVersion

    def _embedding_fields(self) -> dict[str, str | int]:
        return dict(zip(("embedding_model", "embedding_dimensions", "embedding_format"), PROFILE, strict=True))

    def library(self, limit: int, offset: int) -> tuple[list[DocumentSummary], bool]:
        with self._transaction() as session:
            self._authorize(session)
            rows = session.scalars(self._documents().order_by(Document.created_at.desc(), Document.id)
                                   .limit(limit + 1).offset(offset)).all()
            return [DocumentSummary.model_validate(row) for row in rows[:limit]], len(rows) > limit

    def knowledge_detail(self, document_id: UUID, limit: int, offset: int):
        with self._transaction() as session:
            self._authorize(session)
            document = self._document(session, document_id)
            active = self._active(session, document_id)
            rows = session.scalars(self._versions(document_id).order_by(DocumentVersion.version_no.desc())
                                   .limit(limit + 1).offset(offset)).all()
            return (
                DocumentSummary.model_validate(document), [KnowledgeVersion.model_validate(row) for row in rows[:limit]],
                active.id if active else None, len(rows) > limit,
            )

    def _active(self, session: Session, document_id: UUID) -> DocumentVersion | None:
        return session.scalar(self._versions(document_id).where(DocumentVersion.is_active))

    def verify_schema(self) -> None:
        with self._transaction() as session:
            self._authorize(session)
            session.execute(select(DocumentChunk.embedding_bge).limit(0))

    def claim_index(self, document_id: UUID, version_id: UUID, observed_at: datetime, expected_active_id: UUID | None,
                    *, recover: bool) -> KnowledgeVersion | IndexClaim:
        object_id = ObjectIdentity(self.manager.organization_id, document_id, version_id)
        with self._transaction(document_id) as session:
            self._authorize(session)
            document = self._document(session, document_id)
            row = self._processing_row(session, object_id)
            if row.status == "indexed":
                return KnowledgeVersion.model_validate(row)
            active = self._active(session, document_id)
            if (active is not None and active.version_no > row.version_no
                    or expected_active_id != (active.id if active else None) or row.updated_at != observed_at):
                raise DocumentError(409, "knowledge_version_changed")
            if row.status == "processing":
                if not recover or session.scalar(select(func.now())) - row.updated_at < INDEX_CLAIM_TIMEOUT:
                    raise DocumentError(409, "knowledge_index_busy")
            elif recover:
                raise DocumentError(409, "knowledge_version_changed")
            if (row.embedding_model, row.embedding_dimensions, row.embedding_format) != PROFILE:
                raise DocumentError(409, "knowledge_embedding_profile")
            if (row.bucket, row.object_key) != (BUCKET, object_id.key):
                raise DocumentError(409, "source_integrity_failed")
            token = uuid4()
            row.status, row.processing_token, row.error_code = "processing", token, None
            row.updated_at = func.now()
            self._audit(session, row.id, "knowledge_index_recovered" if recover else "knowledge_index_claimed")
            return IndexClaim(object_id, token, expected_active_id, document.title, row.byte_size, row.sha256)

    def finish_index(self, claim: IndexClaim, pages: int | None, embedded: list[tuple[Chunk, list[float]]],
                     error: str | None) -> KnowledgeVersion:
        identity = claim.object
        with self._transaction(identity.document_id) as session:
            self._authorize(session)
            row = self._processing_row(session, identity)
            if row.status != "processing" or row.processing_token != claim.token:
                raise DocumentError(409, "processing_claim_lost")
            active = self._active(session, row.document_id)
            if error not in INDEX_ERRORS and error is not None:
                error = "processing_failed"
            if error is None and claim.active_id != (active.id if active else None):
                error = "knowledge_version_changed"
            if error is None:
                if pages is None or not embedded or any(not 1 <= chunk.page <= pages for chunk, _ in embedded):
                    raise DocumentError(422, "invalid_knowledge_chunks")
                if active is not None:
                    active.is_active = False
                    active.updated_at = func.now()
                    session.flush()
                session.execute(insert(DocumentChunk).values([
                    dict(organization_id=row.organization_id, document_version_id=row.id, ordinal=ordinal,
                         page_start=chunk.page, page_end=chunk.page, section=chunk.section, chunk_text=chunk.text,
                         embedding_bge=_vector(vector))
                    for ordinal, (chunk, vector) in enumerate(embedded, 1)
                ]))
                row.status, row.is_active, row.page_count = "indexed", True, pages
            else:
                row.status, row.error_code = "failed", error
            row.processing_token, row.updated_at = None, func.now()
            self._audit(session, row.id, "knowledge_index_failed" if error else "knowledge_index_published", error)
            session.flush()
            return KnowledgeVersion.model_validate(row)

    def _audit(self, session: Session, version_id: UUID, event: str, error: str | None = None) -> None:
        session.execute(insert(AuditEvent).values(
            organization_id=self.manager.organization_id, actor_kind="manager", actor_profile_id=self.manager.profile_id,
            event_type=event, object_type="document_version", object_id=version_id,
            result="failed" if error else "success", details={"error_code": error} if error else {},
        ))

    @staticmethod
    def scoped_passages(organization_id: UUID):
        return select(
            DocumentChunk.id.label("chunk_id"), Document.id.label("document_id"),
            DocumentVersion.id.label("version_id"), DocumentVersion.version_no, Document.title,
            DocumentChunk.page_start, DocumentChunk.page_end, DocumentChunk.section,
            DocumentChunk.chunk_text.label("text"),
        ).join(DocumentVersion, (
            (DocumentChunk.organization_id == DocumentVersion.organization_id)
            & (DocumentChunk.document_version_id == DocumentVersion.id)
            & (DocumentChunk.kind == DocumentVersion.kind)
        )).join(Document, (
            (Document.organization_id == DocumentVersion.organization_id)
            & (Document.id == DocumentVersion.document_id)
            & (Document.kind == DocumentVersion.kind)
        )).where(
            DocumentChunk.organization_id == organization_id, DocumentChunk.kind == "knowledge",
            DocumentVersion.status == "indexed", Document.archived_at.is_(None),
        )

    def _searchable(self):
        return self.scoped_passages(self.manager.organization_id).where(
            DocumentVersion.is_active, DocumentVersion.embedding_model == EMBEDDING_MODEL,
            DocumentVersion.embedding_dimensions == EMBEDDING_DIMENSIONS,
            DocumentVersion.embedding_format == EMBEDDING_FORMAT,
            DocumentChunk.embedding_bge.is_not(None),
        )

    def has_index(self) -> bool:
        with self._transaction() as session:
            self._authorize(session)
            return session.scalar(select(exists(self._searchable().with_only_columns(DocumentChunk.id)))) is True

    def search(self, vector: list[float], top_k: int) -> list[KnowledgeHit]:
        if not 1 <= top_k <= MAX_RESULTS:
            raise DocumentError(422, "invalid_request")
        distance = DocumentChunk.embedding_bge.op("OPERATOR(extensions.<=>)")(_vector(vector))
        statement = self._searchable().add_columns((1.0 - distance).label("similarity")).order_by(
            distance, DocumentChunk.id,
        ).limit(top_k)
        with self._transaction() as session:
            self._authorize(session)
            return [KnowledgeHit.model_validate(row) for row in session.execute(statement).mappings()]

    def passage(self, identity: UUID) -> KnowledgePassage:
        with self._transaction() as session:
            self._authorize(session)
            row = session.execute(self.scoped_passages(self.manager.organization_id)
                                  .where(DocumentChunk.id == identity)).mappings().one_or_none()
            if row is None:
                raise DocumentError(404, "knowledge_source_not_found")
            return KnowledgePassage.model_validate(row)
