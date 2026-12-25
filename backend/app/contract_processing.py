"""Request-bound orchestration for one fenced extraction attempt."""

from collections.abc import Awaitable, Callable
from hashlib import sha256
from typing import Literal
from uuid import UUID

from anyio import from_thread

from app.contract_analysis.schemas import AnalysisFailure, AnalysisSuccess
from app.contract_analysis.workflow import analyze_with_generation, observe_model_call
from app.core.config import Settings
from app.db.authorization import ManagerContext
from app.db.contract_execution import create_execution_engine, extraction_advance
from app.db.contract_records import ContractError, ExtractionSource, RevisionSnapshot
from app.integrations.database import DatabaseConfigurationError
from app.integrations.document_storage import StorageError, StorageFailure, open_document_storage
from app.pdf_parser import MAX_INPUT_BYTES, ParsedPdf, PdfParseError, parse_pdf


async def _download(settings: Settings, source: ExtractionSource) -> bytes | None:
    async with open_document_storage(settings) as storage:
        return await storage.download(source.identity)


def parse_contract_source(settings: Settings, source: ExtractionSource) -> ParsedPdf | str:
    if not 0 < source.byte_size <= MAX_INPUT_BYTES:
        return "source_integrity_failed"
    try:
        pdf = from_thread.run(_download, settings, source)
        if pdf is None:
            return "source_unavailable"
        if len(pdf) != source.byte_size or sha256(pdf).hexdigest() != source.sha256:
            return "source_integrity_failed"
        return parse_pdf(pdf)
    except StorageError as error:
        return "source_integrity_failed" if error.code == StorageFailure.CONTENT_MISMATCH else "source_unavailable"
    except PdfParseError as error:
        return error.code.value
    except Exception:
        return "execution_failed"


def execute_contract(
    settings: Settings, manager: ManagerContext, identity: UUID, *, operation: Literal["start", "retry"],
    expected_attempt: int, abandoned_advance_id: UUID | None, reverify: Callable[[], Awaitable[None]],
) -> RevisionSnapshot:
    """Own the execution connection on one worker. Bridge only async Storage and Auth calls."""
    try:
        engine = create_execution_engine(settings)
    except DatabaseConfigurationError:
        raise ContractError("database_unavailable") from None
    try:
        with extraction_advance(engine, manager, identity, operation=operation, expected_attempt=expected_attempt,
                                recover_advance_id=abandoned_advance_id) as advance:
            parsed = parse_contract_source(settings, advance.source)
            from_thread.run(reverify)
            if isinstance(parsed, str):
                advance.fail(parsed)
                raise ContractError(parsed)
            try:
                source = advance.source_for(parsed)
            except ContractError as error:
                advance.fail(error.code)
                raise
            try:
                advance.check_active()
            except ContractError as error:
                if error.code in {"source_snapshot_mismatch", "sow_not_eligible", "client_not_found"}:
                    advance.fail("source_integrity_failed")
                raise
            try:
                with observe_model_call() as metrics:
                    outcome = analyze_with_generation(source, settings)
            except Exception:
                from_thread.run(reverify)
                advance.fail("execution_failed")
                raise ContractError("execution_failed") from None
            from_thread.run(reverify)
            if isinstance(outcome, AnalysisFailure):
                advance.fail(outcome.code, provider_error=metrics.error)
                raise ContractError(outcome.code)
            if not isinstance(outcome, AnalysisSuccess):
                advance.fail("invalid_evidence")
                raise ContractError("invalid_snapshot")
            try:
                return advance.complete(parsed, outcome)
            except ContractError as error:
                if error.code in {"invalid_snapshot", "source_snapshot_mismatch", "sow_not_eligible", "client_not_found"}:
                    advance.fail("invalid_evidence" if error.code == "invalid_snapshot" else "source_integrity_failed")
                raise
    finally:
        engine.dispose()
