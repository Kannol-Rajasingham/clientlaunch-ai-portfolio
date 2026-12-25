"""Durable extraction claims on one dedicated PostgreSQL session."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Literal, get_args
from uuid import UUID, uuid4

from pydantic import ValidationError
from pydantic_core import PydanticSerializationError
from sqlalchemy import create_engine, exists, func, insert, select, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.contract_analysis.provider_errors import ProviderErrorDetails
from app.contract_analysis.schemas import (
    MAX_QUOTED_CHARACTERS, AnalysisSuccess, FailureCode, SectionKind, SowEvidence, TrustedSourceV1,
)
from app.contract_analysis.validation import AnalysisError, check_source, normalized
from app.core.config import Settings
from app.db.authorization import ManagerContext
from app.db.contract_records import (
    ContractError, ExtractionSource, RevisionSnapshot, audit, authorize, bound_transaction, extraction_source,
    initiation, revision,
)
from app.db.models import ContractRevision, Initiation
from app.integrations.database import DATABASE_CONNECT_OPTIONS, business_database_url
from app.pdf_parser import ParsedPdf, PdfErrorCode

MAX_EXTRACTION_ATTEMPTS = 2
# Reserved two-integer key for the application-wide runner. The document locks use the bigint namespace.
RUNNER_LOCK = (0x434C4149, 0x4E540001)
SAFE_FAILURES = frozenset(get_args(FailureCode)) | {code.value for code in PdfErrorCode} | {
    "source_unavailable", "source_integrity_failed", "execution_failed",
}
_OWNS_RUNNER_LOCK = text("""
    SELECT pg_catalog.pg_backend_pid() = :pid AND EXISTS (
        SELECT FROM pg_catalog.pg_locks
        WHERE locktype = 'advisory' AND pid = pg_catalog.pg_backend_pid()
          AND classid = CAST(:lock_class AS oid) AND objid = CAST(:lock_object AS oid) AND objsubid = 2
          AND mode = 'ExclusiveLock' AND granted
    )
""")


def create_execution_engine(settings: Settings) -> Engine:
    return create_engine(business_database_url(settings, purpose="runtime"), poolclass=NullPool,
                         connect_args=DATABASE_CONNECT_OPTIONS.copy(), hide_parameters=True,
                         isolation_level="READ COMMITTED")


def _owns_runner_lock(connection: Session | Connection, pid: int) -> bool:
    return connection.scalar(_OWNS_RUNNER_LOCK, {"pid": pid, "lock_class": RUNNER_LOCK[0],
                                                "lock_object": RUNNER_LOCK[1]}) is True


def validated_snapshot(source: TrustedSourceV1, result: AnalysisSuccess) -> AnalysisSuccess:
    try:
        # Revalidate the serialized shape even when an internal caller supplies a model instance.
        if not isinstance(result, AnalysisSuccess):
            raise ContractError("invalid_snapshot")
        snapshot = AnalysisSuccess.model_validate_json(result.model_dump_json(warnings=False))
        check_source(source)
    except (ValidationError, PydanticSerializationError, AnalysisError):
        raise ContractError("invalid_snapshot") from None
    facts, evidence = snapshot.facts, snapshot.evidence
    pdf = source.parsed
    if facts.manager_inputs != source.manager_inputs or (
        evidence.sow_version_id, evidence.sha256, evidence.parser, evidence.parser_version,
    ) != (source.sow_version_id, pdf.sha256, pdf.parser, pdf.parser_version):
        raise ContractError("source_snapshot_mismatch")

    spans = evidence.spans
    ids = {span.id for span in spans}
    locations = {(span.page, span.start, span.end) for span in spans if isinstance(span, SowEvidence)}
    if (len(ids) != len(spans) or len(locations) != len(spans)
            or sum(len(span.quotation) for span in spans) > MAX_QUOTED_CHARACTERS):
        raise ContractError("invalid_snapshot")
    for span in spans:
        if not isinstance(span, SowEvidence) or span.page > pdf.page_count:
            raise ContractError("invalid_snapshot")
        page = pdf.pages[span.page - 1].text
        if (not span.quotation.strip() or page[span.start:span.end] != span.quotation
                or page.find(span.quotation) != span.start or page.find(span.quotation, span.start + 1) != -1):
            raise ContractError("invalid_snapshot")

    items = (*facts.facts, *facts.timeline)
    item_ids = {item.id for item in items}
    identity_claims = (getattr(facts.identity, key) for key in type(facts.identity).model_fields)
    grounded = (*identity_claims, *items, *facts.sections, *facts.bounds, *facts.dependencies)
    link_ids = [item.target_id for item in items if item.target_id is not None]
    link_ids += [item.anchor for item in facts.timeline if item.anchor not in (None, "commencement")]
    link_ids += [item.item_id for item in facts.bounds]
    link_ids += [item.dependent_id for item in facts.dependencies]
    link_ids += [item.prerequisite_id for item in facts.dependencies if item.prerequisite_id is not None]
    issues = (*facts.missing_information, *facts.contradictions)
    link_ids += [identity for group in (*facts.sections, *issues) for identity in group.item_ids]
    blocks = {issue.blocks for issue in issues}
    client = facts.identity.client_name
    client_conflict = client.state == "conflicting" or (
        client.value is not None and source.manager_inputs.client_name is not None
        and normalized(client.value) != normalized(source.manager_inputs.client_name)
    )
    if (len(item_ids) != len(items) or {section.kind for section in facts.sections} != set(get_args(SectionKind))
            or any(not set(item.evidence_ids) <= ids for item in grounded) or not set(link_ids) <= item_ids
            or (facts.gates.planning_blocked, facts.gates.scheduling_blocked, facts.gates.approval_blocked) != (
                "planning" in blocks, bool(blocks & {"planning", "scheduling"}), bool(blocks - {None}),
            ) or client_conflict and not any(issue.code == "client_identity_conflict" and issue.blocks == "planning"
                                            for issue in facts.contradictions)):
        raise ContractError("invalid_snapshot")
    return snapshot


class ExtractionAdvance:
    """The caller keeps this handle inside the context that acquired the session lock."""

    def __init__(self, connection: Connection, pid: int, manager: ManagerContext, initiation_id: UUID,
                 advance_id: UUID, source: ExtractionSource) -> None:
        self._connection = connection
        self._driver = connection.connection.driver_connection
        self._pid = pid
        self._manager = manager
        self._initiation_id = initiation_id
        self._advance_id = advance_id
        self._source = source

    @property
    def advance_id(self) -> UUID:
        return self._advance_id

    @property
    def source(self) -> ExtractionSource:
        return self._source

    def source_for(self, parsed: ParsedPdf) -> TrustedSourceV1:
        if (parsed.sha256, parsed.byte_length, parsed.page_count) != (
            self.source.sha256, self.source.byte_size, self.source.page_count,
        ):
            raise ContractError("source_integrity_failed")
        source = TrustedSourceV1(self.source.identity.version_id, parsed, self.source.inputs)
        try:
            check_source(source)
        except AnalysisError:
            raise ContractError("source_integrity_failed") from None
        return source

    @contextmanager
    def _transition(self) -> Iterator[tuple[Session, Initiation]]:
        connection = self._connection
        if connection.closed or connection.invalidated or connection.connection.driver_connection is not self._driver:
            raise ContractError("execution_session_lost")
        try:
            with Session(connection, expire_on_commit=False) as session, session.begin():
                bound_transaction(session)
                if not _owns_runner_lock(session, self._pid):
                    raise ContractError("execution_session_lost")
                authorize(session, self._manager)
                row = initiation(session, self._manager, self._initiation_id, lock=True)
                authorize(session, self._manager)
                if (row.workflow_status, row.stage, row.pending_action, row.advance_id) != (
                    "running", "contract", None, self.advance_id,
                ) or revision(session, row) is not None:
                    raise ContractError("stale_execution_claim")
                yield session, row
        except SQLAlchemyError:
            raise ContractError("database_unavailable") from None

    def complete(self, parsed: ParsedPdf, outcome: AnalysisSuccess) -> RevisionSnapshot:
        snapshot = validated_snapshot(self.source_for(parsed), outcome)
        with self._transition() as (session, row):
            if extraction_source(session, row) != self.source:
                raise ContractError("source_snapshot_mismatch")
            authorize(session, self._manager)
            # Extraction owns the first revision. Only later review/clarification may append to it.
            revision_id = uuid4()
            session.execute(insert(ContractRevision).values(
                id=revision_id, organization_id=row.organization_id, initiation_id=row.id,
                revision_no=1, schema_version=1, source="extraction", facts=snapshot.facts.model_dump(mode="json"),
                evidence=snapshot.evidence.model_dump(mode="json"),
            ))
            row.pending_action = "contract_review"
            _clear_claim(row, "waiting", None)
            audit(session, row, self._manager, "extraction_completed", advance_id=self.advance_id,
                  revision_id=revision_id)
            return RevisionSnapshot(revision_id, 1, snapshot.facts, snapshot.evidence)

    def check_active(self) -> None:
        with self._transition() as (session, row):
            if extraction_source(session, row) != self.source:
                raise ContractError("source_snapshot_mismatch")
            authorize(session, self._manager)

    def fail(self, code: str, *, provider_error: ProviderErrorDetails | None = None) -> None:
        # Unknown exception text never enters durable state or audit details.
        safe = code if code in SAFE_FAILURES else "execution_failed"
        with self._transition() as (session, row):
            _clear_claim(row, "failed", safe)
            audit(session, row, self._manager, "extraction_failed", advance_id=self.advance_id, error_code=safe,
                  provider_error=provider_error)


def _clear_claim(row: Initiation, status: str, error: str | None) -> None:
    row.workflow_status = status
    row.advance_id = None
    row.advance_started_at = None
    row.last_error_code = error
    row.updated_at = func.now()


@contextmanager
def _runner_lock(connection: Connection, verify_start: Callable[[Session], None]) -> Iterator[int]:
    driver = connection.connection.driver_connection
    with Session(connection, expire_on_commit=False) as session, session.begin():
        bound_transaction(session)
        verify_start(session)
        pid, locked = session.execute(select(
            func.pg_catalog.pg_backend_pid(), func.pg_catalog.pg_try_advisory_lock(*RUNNER_LOCK),
        )).one()
    if not locked:
        raise ContractError("execution_busy")
    try:
        if connection.invalidated or connection.connection.driver_connection is not driver:
            raise ContractError("execution_session_lost")
        yield pid
    finally:
        # Never reconnect to release a lock held by another PostgreSQL session.
        if not connection.closed and not connection.invalidated and connection.connection.driver_connection is driver:
            try:
                with connection.begin():
                    released = _owns_runner_lock(connection, pid) and connection.scalar(
                        select(func.pg_catalog.pg_advisory_unlock(*RUNNER_LOCK)),
                    )
                    if not released:
                        connection.invalidate()
            except SQLAlchemyError:
                connection.invalidate()


@contextmanager
def extraction_advance(engine: Engine, manager: ManagerContext, initiation_id: UUID, *,
                       recover_advance_id: UUID | None = None, expected_attempt: int | None = None,
                       operation: Literal["start", "retry"] | None = None) -> Iterator[ExtractionAdvance]:
    """Claim or explicitly replace an abandoned claim. Closing alone preserves an unfinished claim."""
    if not isinstance(engine.pool, NullPool):
        raise ContractError("dedicated_session_required")
    try:
        with engine.connect() as connection, _runner_lock(connection, lambda session: authorize(session, manager)) as pid:
            with Session(connection, expire_on_commit=False) as session, session.begin():
                bound_transaction(session)
                if not _owns_runner_lock(session, pid):
                    raise ContractError("execution_session_lost")
                authorize(session, manager)
                row = initiation(session, manager, initiation_id, lock=True)
                authorize(session, manager)
                if expected_attempt is not None and row.advance_attempts != expected_attempt:
                    raise ContractError("attempt_changed")
                if operation == "start" and (row.workflow_status != "draft" or recover_advance_id is not None):
                    raise ContractError("extraction_not_ready")
                if operation == "retry" and recover_advance_id is None and row.workflow_status != "failed":
                    raise ContractError("execution_recovery_required" if row.workflow_status == "running"
                                        else "extraction_not_ready")
                if recover_advance_id is not None:
                    if row.workflow_status != "running" or row.advance_id != recover_advance_id:
                        raise ContractError("stale_execution_claim")
                elif session.scalar(select(exists().where(Initiation.workflow_status == "running"))):
                    raise ContractError("execution_recovery_required")
                elif row.workflow_status not in {"draft", "failed"}:
                    raise ContractError("extraction_not_ready")
                if row.stage != "contract" or row.pending_action is not None or revision(session, row) is not None:
                    raise ContractError("extraction_not_ready")
                exhausted = row.advance_attempts >= MAX_EXTRACTION_ATTEMPTS
                if exhausted and recover_advance_id is not None:
                    _clear_claim(row, "failed", "extraction_attempts_exhausted")
                    audit(session, row, manager, "extraction_recovery_exhausted", advance_id=recover_advance_id,
                          error_code="extraction_attempts_exhausted")
                if not exhausted:
                    source = extraction_source(session, row)
                    authorize(session, manager)
                    advance_id = uuid4()
                    row.workflow_status = "running"
                    row.advance_id = advance_id
                    row.advance_started_at = row.updated_at = func.now()
                    row.advance_attempts += 1
                    row.last_error_code = None
                    event = "extraction_claimed" if recover_advance_id is None else "extraction_recovered"
                    audit(session, row, manager, event, advance_id=advance_id)
            if exhausted:
                raise ContractError("extraction_attempts_exhausted")
            yield ExtractionAdvance(connection, pid, manager, initiation_id, advance_id, source)
    except SQLAlchemyError:
        raise ContractError("database_unavailable") from None
