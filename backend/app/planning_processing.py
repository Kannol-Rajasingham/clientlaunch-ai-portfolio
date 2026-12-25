"""Run one planning request with the existing dedicated PostgreSQL runner."""

from collections.abc import Awaitable, Callable
from uuid import UUID

from anyio import from_thread
from starlette.exceptions import HTTPException

from app.core.config import Settings
from app.db.authorization import ManagerContext
from app.db.contract_execution import create_execution_engine
from app.db.contract_records import ContractError, authorize, contract_transaction
from app.db.document_records import DocumentError
from app.db.knowledge_records import KnowledgeRecords
from app.db.planning_records import MAX_PLANNING_ATTEMPTS, PLAN_FAILURES, planning_advance
from app.db.session import RuntimeDatabase
from app.db.staffing_records import resource_directory
from app.integrations.database import DatabaseConfigurationError
from app.integrations.gemini import create_gemini_model
from app.integrations.generation import create_generation_model
from app.knowledge import embed_search, knowledge_embedder
from app.planning import PlanningError, PlanningProviderError, generate_plan


def _roster_skills(database: RuntimeDatabase, manager: ManagerContext) -> tuple[frozenset[str], ...]:
    with contract_transaction(database.engine) as session:
        authorize(session, manager)
        members = resource_directory(session, manager.organization_id)
        return tuple(item.skills for item in members.values() if item.weekly_minutes > 0 and item.skills)


def execute_planning(
    settings: Settings, database: RuntimeDatabase, manager: ManagerContext, identity: UUID, expected_revision: UUID,
    expected_attempt: int, recovery: UUID | None, reverify: Callable[[], Awaitable[None]],
) -> None:
    try:
        engine = create_execution_engine(settings)
    except DatabaseConfigurationError:
        raise ContractError("database_unavailable") from None
    try:
        from_thread.run(reverify)
        knowledge = KnowledgeRecords(database, manager)
        roster_skills = ()
        if expected_attempt < MAX_PLANNING_ATTEMPTS:
            try:
                if not knowledge.has_index():
                    raise ContractError("planning_insufficient_knowledge")
                embedder = knowledge_embedder(settings)
            except DocumentError:
                raise ContractError("planning_retrieval_unavailable") from None
            if settings.generation_provider == "groq":
                roster_skills = _roster_skills(database, manager)
        with planning_advance(engine, manager, identity, expected_revision, expected_attempt, recovery) as advance:
            if advance is None:
                return

            def check_active() -> None:
                from_thread.run(reverify)
                advance.check_active()

            try:
                if settings.generation_provider == "gemini" and not (settings.planning_model or "").strip():
                    raise PlanningError("planning_unavailable")
                model = create_generation_model(settings, settings.planning_model, 20, create_gemini_model)

                def search(query: str, top_k: int):
                    vector = embed_search(embedder, query)
                    check_active()
                    return knowledge.search(vector, top_k)

                draft, report = generate_plan(advance.source.facts, model, search, check_active, roster_skills=roster_skills)
            except (HTTPException, ContractError):
                # Revocation, disconnect, stale claims and session loss leave a fenced recovery record.
                raise
            except PlanningProviderError as error:
                check_active()
                advance.fail(error.code, provider_failure=error.failure)
                return
            except PlanningError as error:
                check_active()
                advance.fail(error.code if error.code in PLAN_FAILURES else "planning_invalid_draft")
                return
            except DocumentError:
                check_active()
                advance.fail("planning_retrieval_unavailable")
                return
            except Exception:
                check_active()
                advance.fail("planning_unavailable")
                return
            check_active()
            try:
                advance.publish(draft, report)
            except ContractError as error:
                if error.code not in {"invalid_snapshot", "planning_source_changed"}:
                    raise
                check_active()
                advance.fail("planning_invalid_draft" if error.code == "invalid_snapshot" else
                             "planning_insufficient_knowledge")
    finally:
        engine.dispose()
