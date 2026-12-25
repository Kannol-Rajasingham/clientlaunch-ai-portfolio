from argparse import Namespace
from collections.abc import Iterator
from contextlib import contextmanager
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, Mock
from uuid import UUID

import psycopg
import pytest
import sqlalchemy
from alembic import command
from alembic.config import Config
from alembic.util import CommandError
from fastapi.testclient import TestClient
from sqlalchemy import (
    CheckConstraint, Column, DateTime, ForeignKeyConstraint, Index, MetaData, Table, UniqueConstraint,
    URL, Uuid, create_engine, text,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Engine
from sqlalchemy.exc import InvalidRequestError, OperationalError
from sqlalchemy.orm import Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.pool import QueuePool
from sqlalchemy.schema import CreateTable

from app.core.config import Settings
from app.db.base import BUSINESS_SCHEMA
from app.db.models import Base
from app.db.session import create_runtime_engine, create_session_factory, runtime_session
from app.integrations.database import DatabaseConfigurationError
from app.main import create_app
from backend.migrations import scope
from backend.migrations.scope import migration_url, schema_filters
from backend.tests.postgres_disposable import (
    ADMIN, DATABASE, MIGRATOR, RUNTIME, connect_disposable, disposable_port, disposable_url, provision_disposable,
)

BACKEND = Path(__file__).resolve().parents[1]
PROJECT_REF = "abcdefghijklmnopqrst"


@pytest.fixture
def block_postgres(monkeypatch):
    connect = Mock(side_effect=AssertionError("Offline tests must not open PostgreSQL connections"))
    monkeypatch.setattr(psycopg, "connect", connect)
    yield
    connect.assert_not_called()


@pytest.fixture
def business_settings(tmp_path):
    ca = tmp_path / "ca with spaces.crt"
    ca.touch()

    def role_url(role: str) -> str:
        return URL.create(
            "postgresql+psycopg", username=f"{role}.{PROJECT_REF}", password="synthetic:%-password",
            host="example.pooler.supabase.com", database="postgres",
            query={"sslmode": "verify-full", "sslrootcert": str(ca)},
        ).render_as_string(hide_password=False)

    return Settings(
        _env_file=None, database_url=role_url("postgres"),
        migration_database_url=role_url("clientlaunch_migrator"),
        runtime_database_url=role_url("clientlaunch_runtime"),
    )


def test_metadata_schema_and_names(monkeypatch):
    metadata = MetaData(schema=Base.metadata.schema, naming_convention=Base.metadata.naming_convention)
    monkeypatch.setattr(Base, "metadata", metadata)

    class Parent(Base):
        __tablename__ = "parent"

        org_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
        id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)

    child = Table(
        "child", metadata,
        Column("id", Uuid, primary_key=True), Column("org_id", Uuid), Column("parent_id", Uuid),
        Column("created_at", DateTime(timezone=True)), Column("payload", postgresql.JSONB),
        ForeignKeyConstraint(["org_id", "parent_id"], ["clientlaunch.parent.org_id", "clientlaunch.parent.id"]),
        UniqueConstraint("org_id", "parent_id"), CheckConstraint("org_id IS NOT NULL", name="org_required"),
        Index(None, "org_id", "created_at"),
    )
    assert Base.metadata.schema == Parent.__table__.schema == child.schema == "clientlaunch"
    assert Parent.__table__.primary_key.name == "pk_parent"
    assert {constraint.name for constraint in child.constraints} == {
        "pk_child", "fk_child_org_id_parent_id_parent", "uq_child_org_id_parent_id", "ck_child_org_required",
    }
    assert {index.name for index in child.indexes} == {"ix_child_org_id_created_at"}
    ddl = str(CreateTable(child).compile(dialect=postgresql.dialect()))
    assert "REFERENCES clientlaunch.parent (org_id, id)" in ddl
    assert "TIMESTAMP WITH TIME ZONE" in ddl
    assert "JSONB" in ddl


def test_runtime_engine_is_lazy_and_uses_only_its_settings(business_settings, block_postgres):
    engine = create_runtime_engine(business_settings)
    try:
        assert engine.url.username == f"clientlaunch_runtime.{PROJECT_REF}"
        assert engine.url.query["sslmode"] == "verify-full"
        assert engine.hide_parameters
        assert engine.pool.size() == 2
        assert engine.pool.timeout() == 8
        assert engine.pool.checkedout() == 0
        assert engine.dialect.create_connect_args(engine.url)[1]["sslmode"] == "verify-full"
        with create_session_factory(engine)() as session:
            assert session.get_bind() is engine
    finally:
        engine.dispose()


def test_engine_and_alembic_do_not_share_credentials(business_settings, block_postgres):
    url = migration_url(business_settings, target=PROJECT_REF)
    assert url.username == f"clientlaunch_migrator.{PROJECT_REF}"
    assert url.password == "synthetic:%-password"
    with pytest.raises(DatabaseConfigurationError, match="verified project ref"):
        migration_url(business_settings, target="bbbbbbbbbbbbbbbbbbbb")
    with pytest.raises(DatabaseConfigurationError, match="Pass -x target"):
        migration_url(business_settings, target=None)
    without_migrator = business_settings.model_copy(update={"migration_database_url": None})
    with pytest.raises(DatabaseConfigurationError, match="CLIENTLAUNCH_MIGRATION_DATABASE_URL"):
        migration_url(without_migrator, target=PROJECT_REF)
    with pytest.raises(DatabaseConfigurationError, match="assigned shared session-pooler login"):
        migration_url(
            business_settings.model_copy(update={"migration_database_url": business_settings.runtime_database_url}),
            target=PROJECT_REF,
        )
    without_runtime = business_settings.model_copy(update={"runtime_database_url": None})
    with pytest.raises(DatabaseConfigurationError, match="CLIENTLAUNCH_RUNTIME_DATABASE_URL"):
        create_runtime_engine(without_runtime)


def test_health_lifespan_works_with_database_settings_absent(block_postgres, monkeypatch):
    for purpose in ("", "MIGRATION_", "RUNTIME_"):
        monkeypatch.delenv(f"CLIENTLAUNCH_{purpose}DATABASE_URL", raising=False)
    with TestClient(create_app(Settings(_env_file=None))) as client:
        assert client.get("/api/v1/health").status_code == 200


@pytest.fixture
def sqlite_runtime() -> Iterator[tuple[Engine, sessionmaker[Session]]]:
    engine = create_engine("sqlite://", poolclass=QueuePool, pool_size=1, max_overflow=0)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE test_record (id integer PRIMARY KEY)")
        yield engine, create_session_factory(engine)
    finally:
        engine.dispose()


@pytest.mark.parametrize("raise_error", [False, True])
def test_runtime_session_rolls_back_and_releases_connection(sqlite_runtime, raise_error):
    engine, factory = sqlite_runtime
    use_session = contextmanager(runtime_session)
    if raise_error:
        with pytest.raises(RuntimeError, match="interrupted"), use_session(factory) as session:
            session.execute(text("INSERT INTO test_record VALUES (1)"))
            raise RuntimeError("interrupted")
    else:
        with use_session(factory) as session:
            session.execute(text("INSERT INTO test_record VALUES (1)"))

    assert engine.pool.checkedout() == 0
    with pytest.raises(InvalidRequestError):
        session.execute(text("SELECT 1"))
    with use_session(factory) as another_session:
        assert another_session is not session
        assert another_session.scalar(text("SELECT count(*) FROM test_record")) == 0


def test_business_transaction_controls_commit(sqlite_runtime):
    engine, factory = sqlite_runtime
    use_session = contextmanager(runtime_session)
    with use_session(factory) as session, session.begin():
        session.execute(text("INSERT INTO test_record VALUES (1)"))
    with use_session(factory) as session, pytest.raises(RuntimeError), session.begin():
        session.execute(text("INSERT INTO test_record VALUES (2)"))
        raise RuntimeError
    assert engine.pool.checkedout() == 0
    with use_session(factory) as session:
        assert session.execute(text("SELECT id FROM test_record")).scalars().all() == [1]


@pytest.mark.parametrize("name", [None, "auth", "storage", "extensions", "public", "clientlaunch_langgraph"])
def test_autogenerate_filters_other_schemas(name):
    metadata = MetaData(schema="clientlaunch")
    Table("known", metadata, Column("id", Uuid))
    include_name = schema_filters(metadata)
    assert include_name("clientlaunch", "schema", {})
    assert not include_name(name, "schema", {})
    assert not include_name("known", "table", {"schema_name": name, "schema_qualified_table_name": f"{name}.known"})


@pytest.mark.parametrize("table,expected", [("known", True), ("unmanaged", False), ("alembic_version", False)])
def test_autogenerate_filters_unmanaged_table_names(table, expected):
    metadata = MetaData(schema="clientlaunch")
    Table("known", metadata, Column("id", Uuid))
    assert schema_filters(metadata)(
        table, "table", {"schema_name": "clientlaunch", "schema_qualified_table_name": f"clientlaunch.{table}"},
    ) is expected


@pytest.mark.parametrize("table,schema", [("known", "auth"), ("known", None), ("alembic_version", "clientlaunch")])
def test_autogenerate_rejects_out_of_scope_metadata(table, schema):
    metadata = MetaData()
    Table(table, metadata, schema=schema)
    with pytest.raises(CommandError, match="only clientlaunch business tables"):
        schema_filters(metadata)


def test_alembic_empty_history_offline_sql(tmp_path, block_postgres):
    output = StringIO()
    config = Config(str(BACKEND / "alembic.ini"), output_buffer=output)
    config.set_main_option("version_locations", str(tmp_path))
    assert config.get_main_option("sqlalchemy.url") is None
    command.upgrade(config, "head", sql=True)
    assert output.getvalue() == ""
    for invalid_range in ("base:unknown", "unknown:head"):
        with pytest.raises(CommandError, match="Can't locate revision identified by 'unknown'"):
            command.upgrade(config, invalid_range, sql=True)
    assert output.getvalue() == ""


@pytest.mark.parametrize("apply", [False, True])
def test_alembic_verifies_server_identity_before_running_commands(monkeypatch, business_settings, apply):
    url = migration_url(business_settings, target=PROJECT_REF)
    monkeypatch.setattr(scope, "migration_url", Mock(return_value=url))
    engine = MagicMock()
    connection = engine.begin.return_value.__enter__.return_value
    connection.exec_driver_sql.return_value.one.return_value = (
        "postgres", "postgres", "postgres", "pg_catalog", "clientlaunch_migrator",
    )
    monkeypatch.setattr(sqlalchemy, "create_engine", Mock(return_value=engine))
    monkeypatch.setattr(sqlalchemy.event, "listens_for", lambda *_args, **_kwargs: lambda fn: fn)
    config = Config(str(BACKEND / "alembic.ini"), cmd_opts=Namespace(x=["apply=true"] if apply else []))

    with pytest.raises(CommandError, match="Database identity"):
        command.upgrade(config, "head")
    statements = [call.args[0] for call in connection.exec_driver_sql.call_args_list]
    assert ("SET TRANSACTION READ ONLY" in statements) is (not apply)
    assert statements[-2] == "SET LOCAL search_path TO pg_catalog"
    assert statements[-1].startswith("SELECT current_database()")
    engine.dispose.assert_called_once()


def test_alembic_sanitizes_database_errors(monkeypatch, business_settings, block_postgres):
    url = migration_url(business_settings, target=PROJECT_REF)
    monkeypatch.setattr(scope, "migration_url", Mock(return_value=url))
    engine = MagicMock()
    engine.begin.return_value.__enter__.side_effect = OperationalError(None, None, ValueError(url.password))
    monkeypatch.setattr(sqlalchemy, "create_engine", Mock(return_value=engine))
    monkeypatch.setattr(sqlalchemy.event, "listens_for", lambda *_args, **_kwargs: lambda fn: fn)
    config = Config(str(BACKEND / "alembic.ini"))
    with pytest.raises(CommandError, match=r"^Database migration command failed\.$"):
        command.current(config)
    engine.dispose.assert_called_once()


def test_alembic_inspects_fresh_database_without_attempting_ddl(tmp_path, monkeypatch, business_settings, block_postgres):
    url = migration_url(business_settings, target=PROJECT_REF)
    monkeypatch.setattr(scope, "migration_url", Mock(return_value=url))
    engine = MagicMock()
    connection = engine.begin.return_value.__enter__.return_value
    connection.exec_driver_sql.return_value.one.return_value = (
        "postgres", "clientlaunch_migrator", "clientlaunch_migrator", "pg_catalog", "clientlaunch_migrator",
    )
    connection._run_ddl_visitor.side_effect = AssertionError("Alembic attempted DDL during read-only inspection")
    connection.dialect = postgresql.dialect()
    connection.dialect.default_schema_name = "pg_catalog"
    monkeypatch.setattr(connection.dialect, "has_table", Mock(return_value=False))
    inspector = Mock(bind=connection, info_cache={})
    inspector.get_schema_names.return_value = [BUSINESS_SCHEMA]
    inspector.get_table_names.return_value = []
    monkeypatch.setattr("alembic.autogenerate.api.inspect", Mock(return_value=inspector))
    monkeypatch.setattr("alembic.autogenerate.compare.schema.inspect", Mock(return_value=inspector))
    monkeypatch.setattr(sqlalchemy, "create_engine", Mock(return_value=engine))
    monkeypatch.setattr(sqlalchemy.event, "listens_for", lambda *_args, **_kwargs: lambda fn: fn)

    metadata = MetaData(schema=BUSINESS_SCHEMA)
    monkeypatch.setattr(Base, "metadata", metadata)
    config = Config(str(BACKEND / "alembic.ini"), cmd_opts=Namespace(x=[]))
    config.set_main_option("version_locations", str(tmp_path))

    command.current(config, check_heads=True)
    Table("fresh_fixture", metadata, Column("id", Uuid, primary_key=True))
    revision = command.revision(config, message="fresh fixture", autogenerate=True)
    assert revision is not None
    assert "op.create_table('fresh_fixture'" in Path(revision.path).read_text(encoding="utf-8")

    statements = [call.args[0] for call in connection.exec_driver_sql.call_args_list]
    assert statements.count("SET TRANSACTION READ ONLY") == 2
    connection.execute.assert_not_called()


def test_alembic_fixture_offline_sql_has_qualified_version_table(tmp_path, block_postgres):
    (tmp_path / "fixture_rev.py").write_text(
        "from alembic import op\n"
        "import sqlalchemy as sa\n"
        "revision = 'fixture_rev'\n"
        "down_revision = None\n"
        "def upgrade():\n"
        "    op.create_table('offline_fixture', sa.Column('id', sa.Uuid(), primary_key=True), schema='clientlaunch')\n"
        "def downgrade():\n"
        "    op.drop_table('offline_fixture', schema='clientlaunch')\n",
        encoding="utf-8",
    )
    output = StringIO()
    config = Config(str(BACKEND / "alembic.ini"), output_buffer=output)
    config.set_main_option("version_locations", str(tmp_path))
    command.upgrade(config, "head", sql=True)
    statements = output.getvalue()
    assert statements.startswith("BEGIN;\n\nSET LOCAL search_path TO pg_catalog;")
    assert "CREATE TABLE clientlaunch.alembic_version" in statements
    assert "CREATE TABLE clientlaunch.offline_fixture" in statements
    assert "INSERT INTO clientlaunch.alembic_version" in statements
    assert statements.rstrip().endswith("COMMIT;")


@pytest.mark.parametrize("enabled,port", [(None, "45678"), ("1", None), ("1", "5432"), ("1", "65536"), ("1", "15,16")])
def test_disposable_config_requires_enable_and_nondefault_port(monkeypatch, enabled, port):
    for name, value in {"CLIENTLAUNCH_CI_DISPOSABLE": enabled, "CLIENTLAUNCH_CI_POSTGRES_PORT": port}.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match="disposable test target"):
        disposable_port()


@pytest.mark.parametrize("identity", [
    ("postgres", ADMIN, ADMIN, "172.18.0.2", 17, "0.8.2", True),
    (DATABASE, ADMIN, "postgres", "172.18.0.2", 17, "0.8.2", True),
    (DATABASE, ADMIN, ADMIN, None, 17, "0.8.2", True),
    (DATABASE, ADMIN, ADMIN, "172.18.0.2", 16, "0.8.2", True),
    (DATABASE, ADMIN, ADMIN, "172.18.0.2", 17, "0.8.1", True),
    (DATABASE, ADMIN, ADMIN, "172.18.0.2", 17, "0.8.2", False),
])
def test_disposable_provision_checks_server_before_ddl(monkeypatch, identity):
    monkeypatch.setenv("CLIENTLAUNCH_CI_DISPOSABLE", "1")
    monkeypatch.setenv("CLIENTLAUNCH_CI_POSTGRES_PORT", "45678")
    connection = Mock()
    connection.info.hostaddr = "127.0.0.1"
    connection.info.port = 45678
    connection.execute.return_value.fetchone.return_value = identity
    with pytest.raises(ValueError, match="fresh disposable PostgreSQL"):
        provision_disposable(connection)
    statements = [call.args[0] for call in connection.execute.call_args_list]
    assert len(statements) == 2 and statements[1].startswith("SELECT current_database()")


def test_disposable_provision_checks_connected_endpoint_before_sql(monkeypatch):
    monkeypatch.setenv("CLIENTLAUNCH_CI_DISPOSABLE", "1")
    monkeypatch.setenv("CLIENTLAUNCH_CI_POSTGRES_PORT", "45678")
    connection = Mock()
    connection.info.hostaddr = "127.0.0.1"
    connection.info.port = 45679
    with pytest.raises(ValueError, match="explicitly enabled loopback service"):
        provision_disposable(connection)
    connection.execute.assert_not_called()


def test_disposable_connection_uses_exact_loopback_and_synthetic_logins(monkeypatch):
    monkeypatch.setenv("CLIENTLAUNCH_CI_DISPOSABLE", "1")
    monkeypatch.setenv("CLIENTLAUNCH_CI_POSTGRES_PORT", "45678")
    monkeypatch.setenv("CLIENTLAUNCH_MIGRATION_DATABASE_URL", "not-a-disposable-dsn")
    connect = Mock()
    monkeypatch.setattr(psycopg, "connect", connect)
    connect_disposable(ADMIN)
    options = connect.call_args.kwargs
    assert options["host"] == options["hostaddr"] == "127.0.0.1"
    assert options["port"] == 45678 and options["dbname"] == DATABASE
    assert len({options["password"], disposable_url(MIGRATOR).password, disposable_url(RUNTIME).password}) == 3
