import re
from io import StringIO
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import MetaData, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from app.db.models import Base, Document, DocumentVersion
from backend.migrations.scope import schema_filters

PREVIOUS = "1b73a4e2c9d6"
REVISION = "a6f4c8e2b9d1"
UPLOAD_REVISION = "e4b7d9a2c6f0"
BGE_REVISION = "4f786df102a8"
BGE_PREVIOUS = "e31a9d4726bf"
EMBEDDING_PROFILE = "ck_document_versions_embedding_profile"
HISTORICAL_PROFILE = (
    "(kind = 'sow' AND embedding_model IS NULL AND embedding_dimensions IS NULL AND embedding_format IS NULL) "
    "OR (kind = 'knowledge' AND embedding_model IS NOT NULL AND embedding_model ~ '[^[:space:]]' "
    "AND embedding_dimensions IS NOT NULL AND embedding_dimensions = 768 AND embedding_format IS NOT NULL "
    "AND embedding_format ~ '[^[:space:]]')"
)
CONFIG = Path(__file__).resolve().parents[1] / "alembic.ini"


def test_document_models_remain_in_business_metadata():
    assert {
        f"clientlaunch.{name}" for name in (
            "organizations", "profiles", "clients", "employees", "skills", "employee_skills",
            "documents", "document_versions",
        )
    } <= set(Base.metadata.tables)
    include = schema_filters(Base.metadata)
    for model in (Document, DocumentVersion):
        table = model.__table__
        assert include(table.name, "table", {"schema_name": "clientlaunch", "schema_qualified_table_name": table.fullname})
    [profile_key] = [fk for fk in Document.__table__.foreign_key_constraints if len(fk.elements) == 2]
    [version_key] = [fk for fk in DocumentVersion.__table__.foreign_key_constraints if len(fk.elements) == 3]
    assert list(profile_key.column_keys) == ["organization_id", "created_by"]
    assert [element.target_fullname for element in profile_key.elements] == [
        "clientlaunch.profiles.organization_id", "clientlaunch.profiles.id",
    ]
    assert list(version_key.column_keys) == ["organization_id", "document_id", "kind"]
    assert [element.target_fullname for element in version_key.elements] == [
        "clientlaunch.documents.organization_id", "clientlaunch.documents.id", "clientlaunch.documents.kind",
    ]


def test_offline_document_revision_matches_historical_models_and_grants_only_select(monkeypatch):
    def reject_connection(*_args, **_kwargs):
        raise AssertionError("Offline migration attempted a database connection.")

    monkeypatch.setattr("psycopg.connect", reject_connection)
    output = StringIO()
    config = Config(str(CONFIG), output_buffer=output)
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_revision(REVISION).down_revision == PREVIOUS

    command.upgrade(config, f"{PREVIOUS}:{REVISION}", sql=True)
    upgrade = output.getvalue()
    assert re.findall(r"^CREATE TABLE (\S+) \(", upgrade, re.M) == [
        "clientlaunch.documents", "clientlaunch.document_versions",
    ]
    dialect = postgresql.dialect()
    for model in (Document, DocumentVersion):
        table = model.__table__
        if model is DocumentVersion:
            # A later migration replaces this check. Keep the original CREATE TABLE comparison exact.
            historical = MetaData()
            for referenced in {key.referred_table for key in table.foreign_key_constraints}:
                referenced.to_metadata(historical)
            table = table.to_metadata(historical)
            [profile] = [constraint for constraint in table.constraints if constraint.name == EMBEDDING_PROFILE]
            profile.sqltext = text(HISTORICAL_PROFILE)
        pattern = rf"CREATE TABLE {table.fullname} \((.*?)\n\)"
        actual = re.search(pattern, upgrade, re.S).group(1)
        expected = re.search(pattern, str(CreateTable(table).compile(dialect=dialect)), re.S).group(1)
        assert sorted(line.strip().rstrip(",") for line in actual.splitlines()) == sorted(
            line.strip().rstrip(",") for line in expected.splitlines()
        )
    assert set(re.findall(r"^CREATE (?:UNIQUE )?INDEX .*;", upgrade, re.M)) == {
        f"{CreateIndex(index).compile(dialect=dialect)};"
        for model in (Document, DocumentVersion) for index in model.__table__.indexes
    }
    assert re.findall(r"^GRANT .*;", upgrade, re.M) == [
        "GRANT SELECT ON TABLE clientlaunch.documents, clientlaunch.document_versions TO clientlaunch_runtime;"
    ]

    output.seek(0)
    output.truncate()
    command.downgrade(config, f"{REVISION}:{PREVIOUS}", sql=True)
    downgrade = output.getvalue()
    assert re.findall(r"^DROP TABLE (\S+);", downgrade, re.M) == [
        "clientlaunch.document_versions", "clientlaunch.documents",
    ]
    for sql in (upgrade, downgrade):
        assert "SET LOCAL search_path TO pg_catalog;" in sql
        assert sql.strip().startswith("BEGIN;") and sql.strip().endswith("COMMIT;")
        assert not re.search(r"\b(?:public|auth|storage|extensions|clientlaunch_langgraph)\.", sql)
        assert not re.search(r"\b(?:CREATE|ALTER|DROP) (?:SCHEMA|ROLE)|\bALTER DEFAULT PRIVILEGES|\bCASCADE", sql)


def test_bge_replaces_the_historical_check_with_the_exact_current_model_profile():
    output = StringIO()
    config = Config(str(CONFIG), output_buffer=output)
    command.upgrade(config, f"{BGE_PREVIOUS}:{BGE_REVISION}", sql=True)
    sql = " ".join(output.getvalue().split())
    drop = f"ALTER TABLE clientlaunch.document_versions DROP CONSTRAINT {EMBEDDING_PROFILE};"
    add = f"ALTER TABLE clientlaunch.document_versions ADD CONSTRAINT {EMBEDDING_PROFILE} "
    [profile] = [constraint for constraint in DocumentVersion.__table__.constraints if constraint.name == EMBEDDING_PROFILE]
    assert re.findall(re.escape(add) + r"([^;]+);", sql) == [f"CHECK ({profile.sqltext})"]
    assert sql.index(drop) < sql.index(add)


def test_upload_revision_has_only_explicit_column_grants():
    output = StringIO()
    config = Config(str(CONFIG), output_buffer=output)
    assert ScriptDirectory.from_config(config).get_revision(UPLOAD_REVISION).down_revision == REVISION
    changes = [
        "INSERT (id, organization_id, kind, title, created_by) ON TABLE clientlaunch.documents",
        "INSERT (id, organization_id, document_id, kind, version_no, bucket, object_key, sha256, byte_size), "
        "UPDATE (status, processing_token, page_count, error_code, updated_at) ON TABLE clientlaunch.document_versions",
    ]
    for action, start, end, verb, direction in [
        (command.upgrade, REVISION, UPLOAD_REVISION, "GRANT", "TO"),
        (command.downgrade, UPLOAD_REVISION, REVISION, "REVOKE", "FROM"),
    ]:
        output.seek(0)
        output.truncate()
        action(config, f"{start}:{end}", sql=True)
        statements = [
            line.strip() for line in output.getvalue().splitlines() if line.strip() and not line.startswith("--")
        ]
        expected = [f"{verb} {change} {direction} clientlaunch_runtime;" for change in changes]
        assert statements[:2] == ["BEGIN;", "SET LOCAL search_path TO pg_catalog;"]
        assert sorted(statements[2:4]) == sorted(expected)
        assert statements[4:] == [
            f"UPDATE clientlaunch.alembic_version SET version_num='{end}' "
            f"WHERE clientlaunch.alembic_version.version_num = '{start}';", "COMMIT;",
        ]
