from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.authorization import require_manager_context
from app.db import business_queries as queries
from app.db.authorization import ManagerContext
from app.db.session import RuntimeDatabase
from app.integrations.database import DatabaseConfigurationError

_NO_STORE = {"Cache-Control": "no-store"}
Manager = Annotated[ManagerContext, Depends(require_manager_context)]


async def no_store(response: Response) -> None:
    response.headers.update(_NO_STORE)


router = APIRouter(tags=["business"], dependencies=[Depends(no_store)])


class DirectoryParams(queries.Pagination):
    include_inactive: bool = False


@contextmanager
def business_session(request: Request) -> Iterator[Session]:
    database = getattr(request.app.state, "runtime_database", None)
    if not isinstance(database, RuntimeDatabase):
        raise HTTPException(503, "Application database unavailable.", headers=_NO_STORE)
    try:
        sessions = database.session_factory()
        with sessions() as session:
            yield session
    except (DatabaseConfigurationError, SQLAlchemyError):
        raise HTTPException(503, "Application database unavailable.", headers=_NO_STORE) from None


@router.get("/clients")
def list_clients(
    request: Request, manager: Manager, page: Annotated[DirectoryParams, Query()],
) -> queries.Page[queries.ClientRecord]:
    with business_session(request) as session:
        return queries.list_clients(session, manager.organization_id, page, include_inactive=page.include_inactive)


@router.get("/clients/{client_id}")
def get_client(request: Request, manager: Manager, client_id: UUID) -> queries.ClientRecord:
    with business_session(request) as session:
        client = queries.get_client(session, manager.organization_id, client_id)
    if client is None:
        raise HTTPException(404, "Resource not found.", headers=_NO_STORE)
    return client


@router.get("/employees")
def list_employees(
    request: Request, manager: Manager, page: Annotated[DirectoryParams, Query()],
) -> queries.Page[queries.EmployeeRecord]:
    with business_session(request) as session:
        return queries.list_employees(session, manager.organization_id, page, include_inactive=page.include_inactive)


@router.get("/employees/{employee_id}")
def get_employee(request: Request, manager: Manager, employee_id: UUID) -> queries.EmployeeDetail:
    with business_session(request) as session:
        employee = queries.get_employee(session, manager.organization_id, employee_id)
    if employee is None:
        raise HTTPException(404, "Resource not found.", headers=_NO_STORE)
    return employee


@router.get("/skills")
def list_skills(
    request: Request, manager: Manager, page: Annotated[queries.Pagination, Query()],
) -> queries.Page[queries.SkillRecord]:
    with business_session(request) as session:
        return queries.list_skills(session, manager.organization_id, page)
