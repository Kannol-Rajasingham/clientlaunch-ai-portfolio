import re
import subprocess
import sys
from io import StringIO
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Boolean, CheckConstraint, DateTime, Integer, Text, UniqueConstraint, Uuid
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from app.db.models import Base, Client, Employee, EmployeeSkill, Organization, Profile, Skill

CONFIG = Path(__file__).resolve().parents[1] / "alembic.ini"
REVISION = "1b73a4e2c9d6"
MODEL_CLASSES = (Organization, Profile, Client, Employee, Skill, EmployeeSkill)
TABLES = ("organizations", "profiles", "clients", "employees", "skills", "employee_skills")
EXPECTED_KEYS = {
    "organizations": ("slug",),
    "profiles": ("auth_user_id", "organization_id_id"),
    "clients": ("organization_id_id", "organization_id_code"),
    "employees": ("organization_id_id", "organization_id_code"),
    "skills": ("organization_id_id", "organization_id_slug"),
    "employee_skills": (),
}
EXPECTED_CHECKS = {
    "organizations": ("slug_format", "name_nonblank", "time_zone_nonblank"),
    "profiles": ("display_name_nonblank", "manager_role"),
    "clients": (
        "code_nonblank", "name_nonblank", "contact_name_nonblank", "contact_email_nonblank",
        "contact_fields_paired", "contact_verification_requires_email",
    ),
    "employees": ("code_nonblank", "display_name_nonblank", "weekly_capacity_range", "capacity_lock_guard"),
    "skills": ("slug_format", "name_nonblank"),
    "employee_skills": (),
}
EXPECTED_INDEXES = {
    "profiles": ("organization_id", "is_active", "id"),
    "clients": ("organization_id", "is_active", "name", "id"),
    "employees": ("organization_id", "is_active", "display_name", "id"),
    "employee_skills": ("organization_id", "skill_id", "employee_id"),
}


def test_identity_models_remain_registered_in_the_business_schema():
    assert tuple(model.__tablename__ for model in MODEL_CLASSES) == TABLES
    assert {f"clientlaunch.{table}" for table in TABLES} <= set(Base.metadata.tables)
    for model in MODEL_CLASSES:
        assert model.__table__.schema == "clientlaunch"


@pytest.mark.parametrize("model,fields", [
    (Organization, {"slug": Text, "name": Text, "time_zone": Text, "is_active": Boolean}),
    (Profile, {"auth_user_id": Uuid, "display_name": Text, "role": Text, "is_active": Boolean}),
    (Client, {
        "code": Text, "name": Text, "contact_name": Text, "contact_email": Text,
        "contact_verified_at": DateTime, "is_active": Boolean,
    }),
    (Employee, {"code": Text, "display_name": Text, "weekly_capacity_minutes": Integer,
                "capacity_lock_guard": Boolean, "is_active": Boolean}),
    (Skill, {"slug": Text, "name": Text}),
    (EmployeeSkill, {"employee_id": Uuid, "skill_id": Uuid}),
])
def test_model_column_types_nullability_and_server_defaults(model, fields):
    expected = {"created_at": DateTime, **fields}
    defaults = {"created_at": "now()"}
    if model is not Organization:
        expected["organization_id"] = Uuid
    if model is not EmployeeSkill:
        expected["id"] = Uuid
        defaults["id"] = "gen_random_uuid()"
    if "is_active" in expected:
        defaults["is_active"] = "true"
    if "capacity_lock_guard" in expected:
        defaults["capacity_lock_guard"] = "true"
    if model is Profile:
        defaults["role"] = "'manager'"

    columns = model.__table__.columns
    assert set(columns.keys()) == expected.keys()
    for name, expected_type in expected.items():
        column = columns[name]
        assert type(column.type) is expected_type
        assert column.nullable == (name in {"auth_user_id", "contact_name", "contact_email", "contact_verified_at"})
        assert column.default is None
        if expected_type is DateTime:
            assert column.type.timezone
        if expected_type is Uuid:
            assert column.type.native_uuid and column.type.as_uuid
        if name in defaults:
            assert str(column.server_default.arg) == defaults[name]
        else:
            assert column.server_default is None


@pytest.mark.parametrize("name", TABLES)
def test_named_constraints_indexes_and_restrictive_foreign_keys(name):
    table = Base.metadata.tables[f"clientlaunch.{name}"]
    assert table.primary_key.name == f"pk_{name}"
    assert tuple(table.primary_key.columns.keys()) == (
        ("organization_id", "employee_id", "skill_id") if name == "employee_skills" else ("id",)
    )
    assert {c.name for c in table.constraints if isinstance(c, UniqueConstraint)} == {
        f"uq_{name}_{key}" for key in EXPECTED_KEYS[name]
    }
    assert {c.name for c in table.constraints if isinstance(c, CheckConstraint)} == {
        f"ck_{name}_{check}" for check in EXPECTED_CHECKS[name]
    }
    index_columns = EXPECTED_INDEXES.get(name)
    assert {index.name: tuple(index.columns.keys()) for index in table.indexes} == (
        {f"ix_{name}_{'_'.join(index_columns)}": index_columns} if index_columns else {}
    )

    targets = {} if name == "organizations" else {("organization_id",): ("clientlaunch.organizations.id",)}
    if name == "employee_skills":
        targets["organization_id", "employee_id"] = ("clientlaunch.employees.organization_id", "clientlaunch.employees.id")
        targets["organization_id", "skill_id"] = ("clientlaunch.skills.organization_id", "clientlaunch.skills.id")
    assert {
        tuple(fk.columns.keys()): tuple(element.target_fullname for element in fk.elements)
        for fk in table.foreign_key_constraints
    } == targets
    for fk in table.foreign_key_constraints:
        assert fk.name == f"fk_{name}_{'_'.join(fk.columns.keys())}_{fk.referred_table.name}"
        assert fk.ondelete == fk.onupdate == "RESTRICT"

    for item in [*table.constraints, *table.indexes]:
        assert len(item.name.encode("utf-8")) <= 63


def test_first_revision_structure_and_postgresql_offline_sql(monkeypatch):
    def no_connection(*_args, **_kwargs):
        pytest.fail("Offline migration must not open a database connection")

    monkeypatch.setattr("psycopg.connect", no_connection)
    output = StringIO()
    config = Config(str(CONFIG), output_buffer=output)
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_bases() == [REVISION]
    assert scripts.get_revision(REVISION).down_revision is None

    command.upgrade(config, f"base:{REVISION}", sql=True)
    upgrade = output.getvalue()
    order = ("alembic_version", *TABLES)
    assert re.findall(r"^CREATE TABLE clientlaunch\.(\w+) \(", upgrade, re.M) == list(order)
    assert upgrade.count("CREATE TABLE ") == len(order)
    assert f"INSERT INTO clientlaunch.alembic_version (version_num) VALUES ('{REVISION}')" in upgrade
    assert upgrade.splitlines()[0] == "BEGIN;"
    assert "SET LOCAL search_path TO pg_catalog;" in upgrade
    assert upgrade.rstrip().endswith("COMMIT;")

    # Compare each rendered column, constraint, and index with PostgreSQL model DDL.
    dialect = postgresql.dialect()
    for model in MODEL_CLASSES:
        table = model.__table__
        pattern = rf"CREATE TABLE {table.fullname} \((.*?)\n\)"
        actual = re.search(pattern, upgrade, re.S).group(1)
        expected = re.search(pattern, str(CreateTable(table).compile(dialect=dialect)), re.S).group(1)
        # The capacity guard belongs to M5; compare the original employee shape here.
        expected_lines = [line for line in expected.splitlines() if model is not Employee or "capacity_lock_guard" not in line]
        assert sorted(line.strip().rstrip(",") for line in actual.splitlines()) == sorted(
            line.strip().rstrip(",") for line in expected_lines
        )
    assert set(re.findall(r"^CREATE INDEX .*;", upgrade, re.M)) == {
        f"{CreateIndex(index).compile(dialect=dialect)};"
        for model in MODEL_CLASSES for index in model.__table__.indexes
    }
    assert re.findall(r"^GRANT .*;", upgrade, re.M) == [
        f"GRANT SELECT ON TABLE {', '.join(f'clientlaunch.{name}' for name in TABLES)} TO clientlaunch_runtime;"
    ]

    output.seek(0)
    output.truncate()
    command.downgrade(config, f"{REVISION}:base", sql=True)
    downgrade = output.getvalue()
    assert re.findall(r"^DROP TABLE clientlaunch\.(\w+);", downgrade, re.M) == list(reversed(TABLES))
    assert downgrade.count("DROP TABLE ") == len(TABLES)
    assert f"DELETE FROM clientlaunch.alembic_version WHERE clientlaunch.alembic_version.version_num = '{REVISION}'" in downgrade
    assert "CASCADE" not in downgrade
    assert downgrade.rstrip().endswith("COMMIT;")
    assert not re.search(r"\b(?:public|auth|storage|extensions|clientlaunch_langgraph)\.", upgrade + downgrade)
    assert not re.search(r"\b(?:CREATE|ALTER|DROP) (?:SCHEMA|ROLE)|\bALTER DEFAULT PRIVILEGES", upgrade + downgrade)


def test_models_and_application_start_without_database_access(tmp_path):
    subprocess.run([sys.executable, "-c", """
from unittest.mock import patch

with patch('sqlalchemy.create_engine', side_effect=AssertionError('Engine created during import or startup')), \\
     patch('psycopg.connect', side_effect=AssertionError('Database connection opened during import or startup')):
    from app.db.models import Base
    assert len(Base.metadata.tables) == 23
    assert len(Base.registry.mappers) == 13

    from app.main import app
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        assert client.get('/api/v1/health').status_code == 200
"""], cwd=tmp_path, check=True, timeout=20)
