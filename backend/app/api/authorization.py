from typing import Annotated

from fastapi import Depends, HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError

from app.api.authentication import require_authenticated_identity
from app.db.authorization import ManagerContext, resolve_manager_context
from app.db.session import RuntimeDatabase
from app.integrations.database import DatabaseConfigurationError
from app.integrations.supabase_auth import AuthenticatedIdentity


def require_manager_context(
    request: Request,
    identity: Annotated[AuthenticatedIdentity, Depends(require_authenticated_identity)],
) -> ManagerContext:
    """Resolve the authenticated manager on FastAPI's worker thread."""
    database = getattr(request.app.state, "runtime_database", None)
    if not isinstance(database, RuntimeDatabase):
        raise HTTPException(503, "Application database unavailable.")

    try:
        sessions = database.session_factory()
        with sessions() as session:
            manager = resolve_manager_context(session, identity)
    except (DatabaseConfigurationError, SQLAlchemyError):
        raise HTTPException(503, "Application database unavailable.") from None

    if manager is None:
        raise HTTPException(403, "Application access denied.")
    return manager
