"""Execute the allocation graph behind a durable, authorized staffing claim."""

from collections.abc import Awaitable, Callable
from uuid import UUID

from anyio import from_thread
from starlette.exceptions import HTTPException

from app.allocation import MAX_EMPLOYEES, AllocationError, AllocationProviderError, propose_assignments
from app.core.config import Settings
from app.db.authorization import ManagerContext
from app.db.contract_execution import create_execution_engine
from app.db.contract_records import ContractError, authorize, contract_transaction
from app.db.session import RuntimeDatabase
from app.db.staffing_records import MAX_ALLOCATION_ATTEMPTS, availability, claim_staffing, resource_directory
from app.integrations.gemini import create_gemini_model
from app.integrations.generation import create_generation_model, generation_available
from app.scheduling import WorkWindow, project_window


def execute_allocation(settings: Settings, database: RuntimeDatabase, manager: ManagerContext, identity: UUID,
                       expected: UUID, attempt: int, recovery: UUID | None,
                       reverify: Callable[[], Awaitable[None]]) -> None:
    model_name = (settings.allocation_model or "").strip()
    needs_provider = recovery is None or attempt < MAX_ALLOCATION_ATTEMPTS
    if needs_provider and not generation_available(settings, model_name):
        raise ContractError("allocation_unavailable")
    engine = create_execution_engine(settings)
    try:
        from_thread.run(reverify)
        with claim_staffing(engine, manager, identity, expected=expected, expected_attempt=attempt, recovery=recovery) as advance:
            def check_active() -> None:
                from_thread.run(reverify)
                advance.check_active()

            def find(skills: list[str]) -> list[dict]:
                with contract_transaction(database.engine) as session:
                    authorize(session, manager)
                    resources = resource_directory(session, manager.organization_id, skills=skills, limit=MAX_EMPLOYEES)
                    return [{"id": str(item.id), "skills": sorted(item.skills)} for item in resources.values()]

            def check_capacity(employees: list[UUID], window: WorkWindow) -> list[dict]:
                with contract_transaction(database.engine) as session:
                    authorize(session, manager)
                    resources = resource_directory(session, manager.organization_id, identities=employees)
                    return [
                        {"id": str(item.id), "weekly_minutes": item.weekly_minutes,
                         "remaining_minutes_by_workday": [day.minutes for day in item.remaining]}
                        for item in availability(session, manager.organization_id, resources, window)
                    ]

            try:
                window = project_window(advance.source.contract.facts)
                if window is None:
                    raise AllocationError("staffing_blocked")
                model = create_generation_model(settings, model_name, 30, create_gemini_model)
                preferences = propose_assignments(advance.source.base.draft, window, model, find, check_capacity, check_active)
                check_active()
                advance.publish(preferences)
            except AllocationProviderError as error:
                check_active()
                advance.fail(error.code, provider_failure=error.details)
            except AllocationError as error:
                check_active()
                advance.fail(error.code)
            except ContractError as error:
                if error.code != "invalid_staffing_assignment":
                    raise
                check_active()
                advance.fail(error.code)
            except HTTPException:
                raise
            except Exception:
                check_active()
                advance.fail("allocation_unavailable")
    finally:
        engine.dispose()
