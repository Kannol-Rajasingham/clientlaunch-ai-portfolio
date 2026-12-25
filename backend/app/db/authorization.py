from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import MultipleResultsFound
from sqlalchemy.orm import Session

from app.db.models import Organization, Profile
from app.integrations.supabase_auth import AuthenticatedIdentity


@dataclass(frozen=True, slots=True)
class ManagerContext:
    auth_user_id: UUID
    profile_id: UUID
    organization_id: UUID
    display_name: str
    role: Literal["manager"]
    organization_name: str


def resolve_manager_context(session: Session, identity: AuthenticatedIdentity) -> ManagerContext | None:
    auth_user_id = identity.auth_user_id
    if not isinstance(auth_user_id, UUID) or not auth_user_id.int:
        return None

    # Include orphan profiles in the cardinality check and reject them below.
    statement = (
        select(
            Profile.auth_user_id,
            Profile.id.label("profile_id"),
            Profile.organization_id,
            Profile.display_name,
            Profile.role,
            Profile.is_active.label("profile_active"),
            Organization.id.label("joined_organization_id"),
            Organization.name.label("organization_name"),
            Organization.is_active.label("organization_active"),
        )
        .select_from(Profile)
        .outerjoin(Organization, Organization.id == Profile.organization_id)
        .where(Profile.auth_user_id == auth_user_id)
        .limit(2)
    )
    try:
        row = session.execute(statement).one_or_none()
    except MultipleResultsFound:
        return None

    if (
        row is None
        or row.auth_user_id != auth_user_id
        or not isinstance(row.profile_id, UUID)
        or not isinstance(row.joined_organization_id, UUID)
        or row.organization_id != row.joined_organization_id
        or row.profile_active is not True
        or row.organization_active is not True
        or row.role != "manager"
        or not isinstance(row.display_name, str) or not row.display_name.strip()
        or not isinstance(row.organization_name, str) or not row.organization_name.strip()
    ):
        return None

    return ManagerContext(
        auth_user_id=auth_user_id,
        profile_id=row.profile_id,
        organization_id=row.joined_organization_id,
        display_name=row.display_name,
        role="manager",
        organization_name=row.organization_name,
    )
