from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel

from app.api.authorization import require_manager_context
from app.db.authorization import ManagerContext

router = APIRouter(prefix="/auth", tags=["auth"])


class ManagerProfile(BaseModel):
    profile_id: UUID
    organization_id: UUID
    display_name: str
    role: Literal["manager"]
    organization_name: str


@router.get("/me")
async def auth_me(
    response: Response,
    manager: Annotated[ManagerContext, Depends(require_manager_context)],
) -> ManagerProfile:
    response.headers["Cache-Control"] = "no-store"
    return ManagerProfile(
        profile_id=manager.profile_id,
        organization_id=manager.organization_id,
        display_name=manager.display_name,
        role=manager.role,
        organization_name=manager.organization_name,
    )
