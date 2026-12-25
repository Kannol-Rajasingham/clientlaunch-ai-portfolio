"""Organization-scoped directory reads for API handlers and future tools."""

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import and_, select
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session

from app.db.models import Client, Employee, EmployeeSkill, Skill


class Pagination(BaseModel):
    limit: int = Field(default=25, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10_000)


class Page[Item: BaseModel](BaseModel):
    items: list[Item]
    limit: int
    offset: int
    has_more: bool


class ClientRecord(BaseModel):
    id: UUID
    code: str
    name: str
    contact_name: str | None
    contact_email: str | None
    contact_verified_at: datetime | None
    is_active: bool


class EmployeeRecord(BaseModel):
    id: UUID
    code: str
    display_name: str
    weekly_capacity_minutes: int
    is_active: bool


class SkillRecord(BaseModel):
    id: UUID
    slug: str
    name: str


class EmployeeDetail(EmployeeRecord):
    skills: list[SkillRecord]


_CLIENT_FIELDS = (
    Client.id, Client.code, Client.name, Client.contact_name, Client.contact_email,
    Client.contact_verified_at, Client.is_active,
)
_EMPLOYEE_FIELDS = (Employee.id, Employee.code, Employee.display_name, Employee.weekly_capacity_minutes, Employee.is_active)
_SKILL_FIELDS = (Skill.id, Skill.slug, Skill.name)


def _page[Item: BaseModel](rows: Sequence[RowMapping], model: type[Item], page: Pagination) -> Page[Item]:
    return Page[model](
        items=[model.model_validate(row) for row in rows[:page.limit]], limit=page.limit, offset=page.offset,
        has_more=len(rows) > page.limit,
    )


def list_clients(
    session: Session, organization_id: UUID, page: Pagination, *, include_inactive: bool = False,
) -> Page[ClientRecord]:
    statement = select(*_CLIENT_FIELDS).where(Client.organization_id == organization_id)
    if not include_inactive:
        statement = statement.where(Client.is_active.is_(True))
    rows = session.execute(
        statement.order_by(Client.name, Client.id).offset(page.offset).limit(page.limit + 1)
    ).mappings().all()
    return _page(rows, ClientRecord, page)


def get_client(session: Session, organization_id: UUID, client_id: UUID) -> ClientRecord | None:
    row = session.execute(select(*_CLIENT_FIELDS).where(
        Client.organization_id == organization_id, Client.id == client_id,
    )).mappings().one_or_none()
    return ClientRecord.model_validate(row) if row is not None else None


def list_employees(
    session: Session, organization_id: UUID, page: Pagination, *, include_inactive: bool = False,
) -> Page[EmployeeRecord]:
    statement = select(*_EMPLOYEE_FIELDS).where(Employee.organization_id == organization_id)
    if not include_inactive:
        statement = statement.where(Employee.is_active.is_(True))
    rows = session.execute(
        statement.order_by(Employee.display_name, Employee.id).offset(page.offset).limit(page.limit + 1)
    ).mappings().all()
    return _page(rows, EmployeeRecord, page)


def get_employee(session: Session, organization_id: UUID, employee_id: UUID) -> EmployeeDetail | None:
    employee = session.execute(select(*_EMPLOYEE_FIELDS).where(
        Employee.organization_id == organization_id, Employee.id == employee_id,
    )).mappings().one_or_none()
    if employee is None:
        return None

    skills = session.execute(
        select(*_SKILL_FIELDS)
        .select_from(EmployeeSkill)
        .join(Skill, and_(Skill.organization_id == EmployeeSkill.organization_id, Skill.id == EmployeeSkill.skill_id))
        .where(EmployeeSkill.organization_id == organization_id, EmployeeSkill.employee_id == employee_id)
        .order_by(Skill.slug, Skill.id)
    ).mappings().all()
    return EmployeeDetail(**employee, skills=[SkillRecord.model_validate(row) for row in skills])


def list_skills(session: Session, organization_id: UUID, page: Pagination) -> Page[SkillRecord]:
    rows = session.execute(
        select(*_SKILL_FIELDS).where(Skill.organization_id == organization_id)
        .order_by(Skill.slug, Skill.id).offset(page.offset).limit(page.limit + 1)
    ).mappings().all()
    return _page(rows, SkillRecord, page)
