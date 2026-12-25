"""Exercise durable recovery with the real runner and synthetic output in memory."""

from collections.abc import Callable
from time import monotonic, sleep
from uuid import UUID, uuid4

from sqlalchemy import Engine, text

from app.contract_analysis.schemas import AnalysisSuccess
from app.db.authorization import ManagerContext
from app.db.contract_execution import MAX_EXTRACTION_ATTEMPTS, RUNNER_LOCK, extraction_advance
from app.db.contract_records import ContractError
from app.pdf_parser import ParsedPdf
from backend.scripts.document_upload_inspection import require


def _reject(command: Callable, code: str) -> None:
    try:
        command()
    except ContractError as error:
        require(error.code == code, f"Expected recovery rejection {code}.")
    else:
        require(False, f"Expected recovery rejection {code}.")


def _wait_for_disconnect(read_engine: Engine) -> None:
    deadline = monotonic() + 5
    while True:
        with read_engine.begin() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            connection.exec_driver_sql("SET LOCAL statement_timeout TO '5s'")
            locked = connection.scalar(text("""
                SELECT EXISTS (SELECT FROM pg_catalog.pg_locks
                   WHERE locktype='advisory' AND database=(SELECT oid FROM pg_catalog.pg_database
                       WHERE datname=current_database()) AND objsubid=2 AND granted
                   AND classid=CAST(:class_id AS oid) AND objid=CAST(:object_id AS oid))
            """), dict(class_id=RUNNER_LOCK[0], object_id=RUNNER_LOCK[1]))
        if not locked:
            return
        require(monotonic() < deadline, "The abandoned runner lock remained active after disconnect.")
        sleep(0.2)


def verify_durable_recovery(
    engine: Engine, read_engine: Engine, manager: ManagerContext, identity: UUID, parsed: ParsedPdf,
    outcome: AnalysisSuccess, verify: Callable[[str, int, UUID | None, str | None, tuple], None],
    pending: Callable[[str], None],
) -> None:
    """Open at most two dedicated runner sessions. Persist no revision."""
    def attempt(old: UUID | None, expected: int) -> None:
        with extraction_advance(engine, manager, identity, recover_advance_id=old,
                                expected_attempt=expected, operation="retry"):
            require(False, "A rejected recovery unexpectedly acquired a claim.")

    events = (("initiation_created", {}),)
    pending("initial simulated claim")
    with extraction_advance(engine, manager, identity, expected_attempt=0, operation="start") as first:
        old = first.advance_id
        first.source_for(parsed)
        events += (("extraction_claimed", {"advance_id": str(old), "attempt": 1}),)
        verify("running", 1, old, None, events)
        _reject(lambda: attempt(old, 1), "execution_busy")
        verify("running", 1, old, None, events)
        # Mirror the pooler probe. Drop only this claim's physical session.
        first._connection.invalidate()
    _wait_for_disconnect(read_engine)
    _reject(lambda: attempt(None, 1), "execution_recovery_required")
    _reject(lambda: attempt(uuid4(), 1), "stale_execution_claim")
    verify("running", 1, old, None, events)

    pending("recover exact abandoned claim")
    with extraction_advance(engine, manager, identity, recover_advance_id=old,
                            expected_attempt=1, operation="retry") as second:
        current = second.advance_id
        require(current != old, "Recovery reused the abandoned advance ID.")
        events += (("extraction_recovered", {"advance_id": str(current), "attempt": 2}),)
        _reject(lambda: first.complete(parsed, outcome), "execution_session_lost")
        verify("running", 2, current, None, events)
        second._connection.invalidate()
    _wait_for_disconnect(read_engine)

    pending("reconcile the exhausted claim")
    code = "extraction_attempts_exhausted"
    _reject(lambda: attempt(current, MAX_EXTRACTION_ATTEMPTS), code)
    events += (("extraction_recovery_exhausted", {"advance_id": str(current), "attempt": 2, "error_code": code}),)
    verify("failed", 2, None, code, events)
