"""Validate, preview, or seed the synthetic Nexora development dataset."""

import argparse
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from dotenv import dotenv_values
from pydantic import ValidationError
from pydantic_settings import SettingsError
from sqlalchemy import Connection, Table, URL, create_engine, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from app.core.config import Settings
from app.db.base import BUSINESS_SCHEMA
from app.db.models import Client, Employee, EmployeeSkill, Organization, Skill
from app.integrations.database import BUSINESS_DATABASE_ROLES, DATABASE_CONNECT_OPTIONS, DatabaseConfigurationError
from backend.migrations.scope import VERSION_TABLE, migration_url
from backend.scripts.nexora_dataset import NEXORA, CompanyDataset, DatasetError, validate_dataset

ROOT_ENV = Path(__file__).resolve().parents[2] / ".env"
SEED_REVISION = "1b73a4e2c9d6"
OPERATOR_COMPATIBLE_REVISIONS = frozenset({
    SEED_REVISION, "a6f4c8e2b9d1", "e4b7d9a2c6f0", "c3f1a7e9d204", "d6e2b4a8f731",
})
MIGRATOR = BUSINESS_DATABASE_ROLES["migration"]
SEED_TABLES = (Organization.__table__, Client.__table__, Employee.__table__, Skill.__table__, EmployeeSkill.__table__)
SeedValues = dict[str, UUID | str | int | bool | None]


class SeedError(ValueError):
    """A seed operation failed a local or database guard."""


@dataclass
class TablePlan:
    table: Table
    missing: list[SeedValues] = field(default_factory=list)
    existing: int = 0
    conflicts: list[str] = field(default_factory=list)


def development_url(target: str) -> URL:
    if not re.fullmatch(r"[a-z0-9]{20}", target):
        raise SeedError("Pass --target with the verified development project reference.")
    # Prevent libpq environment overrides, including hostaddr and role options.
    if any(name.upper().startswith("PG") for name in os.environ):
        raise SeedError("Run without PG-prefixed environment settings for the seed connection.")
    config = dotenv_values(ROOT_ENV, interpolate=False)
    if config.get("CLIENTLAUNCH_SUPABASE_URL") not in (
        f"https://{target}.supabase.co", f"https://{target}.supabase.co/",
    ):
        raise SeedError("The root project URL does not match the verified development project.")
    settings = Settings(_env_file=None, migration_database_url=config.get("CLIENTLAUNCH_MIGRATION_DATABASE_URL"))
    return migration_url(settings, target=target)


def verify_tls(connection: Connection) -> None:
    if not connection.connection.driver_connection.pgconn.ssl_in_use or connection.scalar(text(
        "SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()"
    )) is not True:
        raise SeedError("The seed connection requires TLS on both pooler legs.")


def plan_entities(connection: Connection, table: Table, key: str, expected: list[SeedValues]) -> TablePlan:
    plan = TablePlan(table)
    organization_id = expected[0].get("organization_id")
    scoped_keys = table.c[key].in_([row[key] for row in expected])
    if organization_id is not None:
        scoped_keys = scoped_keys & (table.c.organization_id == organization_id)
    rows = connection.execute(
        select(*(table.c[name] for name in expected[0])).where(
            table.c.id.in_([row["id"] for row in expected]) | scoped_keys
        )
    ).mappings()
    by_id = {}
    by_key = {}
    for row in rows:
        by_id[row["id"]] = row
        if row.get("organization_id") == organization_id:
            by_key[row[key]] = row
    for seed in expected:
        row_by_id = by_id.get(seed["id"])
        row_by_key = by_key.get(seed[key])
        if row_by_id is None and row_by_key is None:
            plan.missing.append(seed)
        elif row_by_id == seed and row_by_key == seed:
            plan.existing += 1
        else:
            plan.conflicts.append(str(seed[key]))
    return plan


def plan_memberships(
    connection: Connection, organization_id: UUID, employee_codes: dict[UUID, str], expected: set[tuple[UUID, UUID]],
) -> TablePlan:
    table = EmployeeSkill.__table__
    rows = connection.execute(
        select(table.c.employee_id, table.c.skill_id).where(
            table.c.organization_id == organization_id, table.c.employee_id.in_(employee_codes)
        )
    )
    existing = {(employee_id, skill_id) for employee_id, skill_id in rows}
    return TablePlan(
        table,
        missing=[
            {"organization_id": organization_id, "employee_id": employee_id, "skill_id": skill_id}
            for employee_id, skill_id in sorted(expected - existing)
        ],
        existing=len(expected & existing),
        conflicts=[
            f"{employee_codes[employee_id]} (unexpected skill mapping)"
            for employee_id, _ in sorted(existing - expected)
        ],
    )


def plan_seed(connection: Connection, dataset: CompanyDataset) -> tuple[TablePlan, ...]:
    org = dataset.organization
    organization_id = uuid5(NAMESPACE_URL, f"clientlaunch-ai/seed/{org.slug}")
    skill_ids = {slug: uuid5(organization_id, f"skills/{slug}") for slug, _ in dataset.skills}
    employee_ids = {employee.code: uuid5(organization_id, f"employees/{employee.code}") for employee in dataset.employees}
    organization = [{"id": organization_id, "slug": org.slug, "name": org.name, "time_zone": org.time_zone, "is_active": True}]
    clients = [
        {"id": uuid5(organization_id, f"clients/{client.code}"), "organization_id": organization_id,
         "code": client.code, "name": client.name, "contact_name": client.contact_name,
         "contact_email": client.contact_email, "contact_verified_at": None, "is_active": True}
        for client in dataset.clients
    ]
    employees = [
        {"id": employee_ids[employee.code], "organization_id": organization_id, "code": employee.code,
         "display_name": employee.name, "weekly_capacity_minutes": employee.weekly_minutes, "is_active": True}
        for employee in dataset.employees
    ]
    skills = [
        {"id": skill_ids[slug], "organization_id": organization_id, "slug": slug, "name": name}
        for slug, name in dataset.skills
    ]
    memberships = {(employee_ids[employee.code], skill_ids[slug]) for employee in dataset.employees for slug in employee.skills}
    return (
        plan_entities(connection, Organization.__table__, "slug", organization),
        plan_entities(connection, Client.__table__, "code", clients),
        plan_entities(connection, Employee.__table__, "code", employees),
        plan_entities(connection, Skill.__table__, "slug", skills),
        plan_memberships(connection, organization_id, {value: key for key, value in employee_ids.items()}, memberships),
    )


def run_seed(url: URL, dataset: CompanyDataset, *, apply: bool) -> tuple[TablePlan, ...]:
    validate_dataset(dataset)
    engine = create_engine(url, connect_args=DATABASE_CONNECT_OPTIONS.copy(), poolclass=NullPool, hide_parameters=True)
    try:
        with engine.begin() as connection:
            if apply:
                connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            else:
                connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            connection.exec_driver_sql("SET LOCAL search_path TO pg_catalog")
            connection.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
            connection.exec_driver_sql("SET LOCAL lock_timeout = '3s'")
            verify_tls(connection)
            identity = connection.execute(text(
                "SELECT current_database(), session_user, current_user, "
                "(SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = :schema)"
            ), {"schema": BUSINESS_SCHEMA}).one()
            if identity != (url.database, MIGRATOR, MIGRATOR, MIGRATOR):
                raise SeedError("Database, session role, or business schema ownership did not match.")
            if apply:
                # Serialize conflict checks and inserts with other writers while allowing reads.
                tables = ", ".join(table.fullname for table in SEED_TABLES)
                connection.exec_driver_sql(f"LOCK TABLE {tables} IN SHARE ROW EXCLUSIVE MODE")
            versions = connection.exec_driver_sql(f"SELECT version_num FROM {BUSINESS_SCHEMA}.{VERSION_TABLE}").scalars().all()
            if len(versions) != 1 or versions[0] not in OPERATOR_COMPATIBLE_REVISIONS:
                raise SeedError("Expected exactly one reviewed compatible database revision.")
            plans = plan_seed(connection, dataset)
            if apply and not any(plan.conflicts for plan in plans):
                for plan in plans:
                    if plan.missing:
                        connection.execute(plan.table.insert(), plan.missing)
        return plans
    finally:
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("--target", help="Verified Supabase development project reference for a database preview or write.")
    parser.add_argument("--apply", action="store_true", help="Authorize writes to the verified development target.")
    try:
        args, extra = parser.parse_known_args(argv)
    except argparse.ArgumentError:
        print("Invalid seed arguments. See --help.")
        return 1
    if extra or (args.apply and not args.target):
        print("Use --help for supported arguments. Writes require both --target and --apply.")
        return 1

    try:
        if args.target is None:
            validate_dataset(NEXORA)
            print("Offline dry run passed. No database connection opened. Expected records:")
            print(f"organizations=1 clients={len(NEXORA.clients)} employees={len(NEXORA.employees)} "
                  f"skills={len(NEXORA.skills)} employee_skills={sum(len(row.skills) for row in NEXORA.employees)}")
            return 0
        plans = run_seed(development_url(args.target), NEXORA, apply=args.apply)
    except (DatabaseConfigurationError, DatasetError, SeedError) as error:
        print(f"Seed stopped. {error}")
        return 1
    except (SQLAlchemyError, OSError, SettingsError, ValidationError, ValueError):
        print("Seed failed during configuration or database access. Review the target with a read-only preview.")
        return 1

    conflicted = any(plan.conflicts for plan in plans)
    committed = args.apply and not conflicted
    for plan in plans:
        print(f"{plan.table.name}: inserted={len(plan.missing) if committed else 0} "
              f"existing={plan.existing} conflicting={len(plan.conflicts)} missing={0 if committed else len(plan.missing)}")
        for key in plan.conflicts:
            print(f"  Conflict for seed key {key}")
    if conflicted:
        print("Seed stopped because existing records conflict with the manifest. No seed rows were written.")
        return 1
    print("Seed transaction committed." if committed else "Read-only dry run complete.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
