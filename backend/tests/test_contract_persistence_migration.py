import re
from io import StringIO
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from app.db.models import AuditEvent, Base, ContractRevision, Initiation
from backend.migrations.scope import schema_filters

PREVIOUS = "e4b7d9a2c6f0"
REVISION = "c3f1a7e9d204"
CONFIG = Path(__file__).resolve().parents[1] / "alembic.ini"
TABLES = (Initiation.__table__, ContractRevision.__table__, AuditEvent.__table__)


def test_contract_models_register_only_the_approved_additions():
    assert set(Base.metadata.tables) == {
        f"clientlaunch.{name}" for name in (
            "organizations", "profiles", "clients", "employees", "skills", "employee_skills",
            "documents", "document_versions", "initiations", "contract_revisions", "audit_events",
            "document_chunks", "proposal_revisions", "approvals", "projects", "milestones", "tasks",
            "task_dependencies", "task_assignments", "capacity_reservations",
            "clarifications", "email_drafts", "email_deliveries",
        )
    }
    include = schema_filters(Base.metadata)
    for table in TABLES:
        parents = {"schema_name": "clientlaunch", "schema_qualified_table_name": table.fullname}
        assert include(table.name, "table", parents)
        assert all(key.ondelete == key.onupdate == "RESTRICT" for key in table.foreign_key_constraints)

    assert tuple(Initiation.__table__.columns.keys()) == (
        "id", "organization_id", "client_id", "sow_version_id", "sow_kind", "created_by", "thread_id",
        "workflow_status", "stage", "pending_action", "requested_start", "requested_deadline",
        "advance_attempts", "repair_rounds", "advance_id", "advance_started_at", "last_error_code",
        "updated_at", "created_at",
    )
    assert tuple(ContractRevision.__table__.columns.keys()) == (
        "id", "organization_id", "initiation_id", "revision_no", "schema_version", "facts", "evidence",
        "created_by", "source", "created_at",
    )
    assert tuple(AuditEvent.__table__.columns.keys()) == (
        "id", "organization_id", "initiation_id", "actor_kind", "actor_profile_id", "event_type",
        "object_type", "object_id", "result", "details", "created_at",
    )
    [sow_key] = [key for key in Initiation.__table__.foreign_key_constraints if len(key.elements) == 3]
    assert sow_key.column_keys == ["organization_id", "sow_version_id", "sow_kind"]
    assert [element.target_fullname for element in sow_key.elements] == [
        "clientlaunch.document_versions.organization_id", "clientlaunch.document_versions.id",
        "clientlaunch.document_versions.kind",
    ]


def test_offline_contract_migration_matches_models_and_grants_only_select(monkeypatch):
    def reject_connection(*_args, **_kwargs):
        raise AssertionError("Offline migration attempted a database connection.")

    monkeypatch.setattr("psycopg.connect", reject_connection)
    output = StringIO()
    config = Config(str(CONFIG), output_buffer=output)
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_revision(REVISION).down_revision == PREVIOUS

    command.upgrade(config, f"{PREVIOUS}:{REVISION}", sql=True)
    upgrade = output.getvalue()
    names = [table.fullname for table in TABLES]
    assert re.findall(r"^CREATE TABLE (\S+) \(", upgrade, re.M) == names
    dialect = postgresql.dialect()
    for table in TABLES:
        pattern = rf"CREATE TABLE {table.fullname} \((.*?)\n\)"
        actual = re.search(pattern, upgrade, re.S).group(1)
        expected = re.search(pattern, str(CreateTable(table).compile(dialect=dialect)), re.S).group(1)
        assert sorted(line.strip().rstrip(",") for line in actual.splitlines()) == sorted(
            line.strip().rstrip(",") for line in expected.splitlines()
        )
    assert set(re.findall(r"^CREATE (?:UNIQUE )?INDEX .*;", upgrade, re.M)) == {
        f"{CreateIndex(index).compile(dialect=dialect)};"
        for table in TABLES for index in table.indexes
    }
    assert re.findall(r"^GRANT .*;", upgrade, re.M) == [
        "GRANT SELECT ON TABLE clientlaunch.initiations, clientlaunch.contract_revisions, clientlaunch.audit_events "
        "TO clientlaunch_runtime;",
    ]
    assert not re.search(r"^(?:REVOKE|ALTER|DROP) ", upgrade, re.M)

    output.seek(0)
    output.truncate()
    command.downgrade(config, f"{REVISION}:{PREVIOUS}", sql=True)
    downgrade = output.getvalue()
    assert re.findall(r"^DROP TABLE (\S+);", downgrade, re.M) == names[::-1]
    assert not re.search(r"^(?:GRANT|REVOKE|ALTER|CREATE) ", downgrade, re.M)
    for sql in (upgrade, downgrade):
        assert "SET LOCAL search_path TO pg_catalog;" in sql
        assert sql.strip().startswith("BEGIN;") and sql.strip().endswith("COMMIT;")
        assert not re.search(r"\b(?:public|auth|storage|extensions|clientlaunch_langgraph)\.", sql)
        assert not re.search(r"\b(?:CREATE|ALTER|DROP) (?:SCHEMA|ROLE)|\bALTER DEFAULT PRIVILEGES|\bCASCADE", sql)
