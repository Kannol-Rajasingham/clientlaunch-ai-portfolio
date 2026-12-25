import asyncio
import json
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import date
from hashlib import sha256
from io import StringIO
from pathlib import Path
from shutil import copy2, copytree
from threading import Barrier, Event
from uuid import UUID, uuid4, uuid5

import httpx
import pytest
from alembic import command
from alembic.config import Config
from alembic.util import CommandError
from fastapi.testclient import TestClient
from psycopg import errors, sql
from psycopg.types.json import Jsonb
from sqlalchemy import Column, DateTime, ForeignKeyConstraint, MetaData, Table, Uuid, create_engine, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.pool import NullPool

from app import document_processing
from app.api import authentication
from app.core.config import Settings
from app.contract_analysis.schemas import ExtractionCandidateV1
from app.contract_analysis.validation import validate_candidate
from app.db import session as runtime_db
from app.db import contract_execution
from app.db import contract_records
from app.db import contract_review
from app.db.authorization import ManagerContext, resolve_manager_context
from app.db.base import BUSINESS_SCHEMA
from app.db.contract_execution import extraction_advance
from app.db.contract_records import ContractError, ContractRecords
from app.db.contract_review import ReviewCommand, execute_review
from app.db.document_records import DocumentError, DocumentRecords
from app.db.models import Base, Client
from app.integrations.supabase_auth import AuthenticatedIdentity, InvalidAccessToken
from app.integrations.document_storage import BUCKET, ObjectIdentity
from app.main import create_app
from app.pdf_parser import PdfErrorCode, PdfParseError, parse_pdf
from backend.migrations import scope
from backend.scripts import provision_manager, seed_nexora
from backend.scripts.nexora_dataset import NEXORA
from backend.scripts.synthetic_sows import synthetic_sows
from backend.tests.contract_analysis_labels import OBJECTIVE, SCOPE, empty_candidate, labelled_candidate
from backend.tests.test_contract_persistence import INSERT as CONTRACT_INSERT, UPDATE as CONTRACT_UPDATE
from backend.tests.postgres_disposable import (
    ADMIN, API_ROLES, MIGRATOR, PROTECTED_SCHEMAS, RUNTIME, connect_disposable, disposable_case, disposable_url,
    provision_disposable,
)
from backend.tests.test_pdf_parser import synthetic_pdf
from backend.tests.test_grounded_planning import confirmed_atlas  # noqa: F401

pytestmark = pytest.mark.postgres_integration
BACKEND = Path(__file__).resolve().parents[1]
REVISION = "1b73a4e2c9d6"
DOCUMENT_REVISION = "a6f4c8e2b9d1"
UPLOAD_REVISION = "e4b7d9a2c6f0"
CONTRACT_REVISION = "c3f1a7e9d204"
CONTRACT_PERMISSIONS = "d6e2b4a8f731"
REVIEW_PERMISSIONS = "9a4f71c2e605"
M4_REVISION = "b8e4c2a671d0"
M5_REVISION = "c7d2916ae4f0"
M6_REVISION = "e31a9d4726bf"
BGE_REVISION = "4f786df102a8"
BUSINESS_TABLES = ("organizations", "profiles", "clients", "employees", "skills", "employee_skills")
DOCUMENT_TABLES = (*BUSINESS_TABLES, "documents", "document_versions")
CONTRACT_TABLES = ("initiations", "contract_revisions", "audit_events")


@pytest.fixture(scope="module")
def disposable_database():
    with connect_disposable(ADMIN) as admin:
        provision_disposable(admin)


@pytest.fixture
def case_database(disposable_database):
    with disposable_case():
        yield


def protected_inventory():
    with connect_disposable(ADMIN) as admin:
        return admin.execute(
            "SELECT table_schema, table_name FROM information_schema.tables "
            "WHERE table_schema = ANY(%s) ORDER BY 1, 2",
            (list(PROTECTED_SCHEMAS),),
        ).fetchall()


def business_inventory():
    with connect_disposable(ADMIN) as admin:
        return admin.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'clientlaunch' ORDER BY 1"
        ).fetchall()


@pytest.fixture
def foundation_database(case_database):
    with connect_disposable(MIGRATOR) as migrator:
        migrator.execute("CREATE TABLE clientlaunch.unmanaged_sentinel (id integer PRIMARY KEY)")


def test_disposable_case_discards_state_when_setup_raises(disposable_database):
    with pytest.raises(RuntimeError, match="fixture setup failed"):
        with disposable_case() as failed_case:
            assert disposable_url(RUNTIME).database == failed_case
            with connect_disposable(MIGRATOR) as migrator:
                migrator.execute("CREATE TABLE clientlaunch.fixture_only (id integer PRIMARY KEY)")
            raise RuntimeError("fixture setup failed")

    with connect_disposable(ADMIN) as template:
        assert template.execute("SELECT 1 FROM pg_database WHERE datname=%s", (failed_case,)).fetchone() is None
    with disposable_case() as next_case:
        assert next_case != failed_case and business_inventory() == []


def test_disposable_migration_round_trip(tmp_path, monkeypatch, foundation_database):
    def verify_applied_revision(revision_id: str) -> None:
        assert business_inventory() == [
            ("alembic_version",), ("ci_child",), ("ci_parent",), ("unmanaged_sentinel",),
        ]
        with connect_disposable(MIGRATOR) as migrator:
            assert migrator.execute("SELECT version_num FROM clientlaunch.alembic_version").fetchall() == [(revision_id,)]
        assert protected_inventory() == protected_before

    protected_before = protected_inventory()
    initial_business_tables = [("unmanaged_sentinel",)]
    assert business_inventory() == initial_business_tables
    metadata = MetaData(schema=BUSINESS_SCHEMA, naming_convention=Base.metadata.naming_convention)
    Table("ci_parent", metadata, Column("org_id", Uuid, primary_key=True), Column("id", Uuid, primary_key=True))
    Table(
        "ci_child", metadata,
        Column("id", Uuid, primary_key=True), Column("org_id", Uuid), Column("parent_id", Uuid),
        Column("created_at", DateTime(timezone=True)), Column("payload", JSONB),
        ForeignKeyConstraint(["org_id", "parent_id"], ["clientlaunch.ci_parent.org_id", "clientlaunch.ci_parent.id"]),
    )
    monkeypatch.setattr(Base, "metadata", metadata)
    monkeypatch.setattr(scope, "migration_url", lambda _settings, *, target: disposable_url(MIGRATOR))
    monkeypatch.setattr(runtime_db, "business_database_url", lambda _settings, *, purpose: disposable_url(RUNTIME))

    copytree(
        BACKEND / "migrations", tmp_path / "migrations",
        ignore=lambda _path, names: set(names) & {"versions", "__pycache__"},
    )
    (tmp_path / "migrations" / "versions").mkdir()
    config = Config(cmd_opts=Namespace(x=[]))
    config.set_main_option("script_location", str(tmp_path / "migrations"))

    command.current(config, check_heads=True)
    assert business_inventory() == initial_business_tables
    revision = command.revision(config, message="CI fixture", autogenerate=True)
    assert revision is not None
    assert business_inventory() == initial_business_tables
    assert protected_inventory() == protected_before

    with pytest.raises(CommandError, match="read-only"):
        command.upgrade(config, "head")
    assert business_inventory() == initial_business_tables

    config.cmd_opts.x = ["apply=true"]
    command.upgrade(config, "head")
    verify_applied_revision(revision.revision)
    config.cmd_opts.x = []
    command.current(config, check_heads=True)
    command.check(config)

    engine = runtime_db.create_runtime_engine(Settings(_env_file=None))
    try:
        sessions = runtime_db.create_session_factory(engine)
        with sessions() as session, pytest.raises(ProgrammingError) as denied:
            session.execute(text("SELECT id FROM clientlaunch.ci_parent"))
        assert denied.value.orig.sqlstate == "42501"

        with connect_disposable(MIGRATOR) as migrator:
            migrator.execute("GRANT SELECT ON clientlaunch.ci_parent TO clientlaunch_runtime")
        with sessions() as session:
            assert session.execute(text("SELECT id FROM clientlaunch.ci_parent")).all() == []
        with sessions() as session, pytest.raises(ProgrammingError) as denied:
            session.execute(text("DELETE FROM clientlaunch.ci_parent"))
        assert denied.value.orig.sqlstate == "42501"
    finally:
        engine.dispose()

    config.cmd_opts.x = ["apply=true"]
    command.downgrade(config, "base")
    assert business_inventory() == [("alembic_version",), ("unmanaged_sentinel",)]
    with connect_disposable(MIGRATOR) as migrator:
        assert migrator.execute("SELECT version_num FROM clientlaunch.alembic_version").fetchall() == []
    assert protected_inventory() == protected_before

    command.upgrade(config, "head")
    verify_applied_revision(revision.revision)
    config.cmd_opts.x = []
    command.current(config, check_heads=True)
    command.check(config)


@pytest.fixture
def permanent_migration_config(case_database, monkeypatch):
    monkeypatch.setattr(scope, "migration_url", lambda _settings, *, target: disposable_url(MIGRATOR))
    return Config(str(BACKEND / "alembic.ini"), cmd_opts=Namespace(x=["apply=true"]))


def assert_permanent_revision(config, previous_inventory):
    command.current(config, check_heads=True)
    command.check(config)
    assert business_inventory() == sorted((name,) for name in (*BUSINESS_TABLES, "alembic_version"))
    assert protected_inventory() == previous_inventory
    with connect_disposable(MIGRATOR) as migrator:
        assert migrator.execute("SELECT version_num FROM clientlaunch.alembic_version").fetchall() == [(REVISION,)]
    with connect_disposable(ADMIN) as admin:
        assert admin.execute(
            "SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'clientlaunch'"
        ).fetchone() == (MIGRATOR,)
        assert admin.execute(
            "SELECT DISTINCT pg_get_userbyid(c.relowner) FROM pg_class AS c "
            "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'clientlaunch' AND c.relkind = 'r'"
        ).fetchall() == [(MIGRATOR,)]


def historical_migration_view(config, path, monkeypatch, revisions, tables):
    for revision in revisions:
        copy2(next((BACKEND / "migrations" / "versions").glob(f"{revision}_*.py")), path)
    config.set_main_option("version_locations", str(path))
    metadata = MetaData(schema=BUSINESS_SCHEMA, naming_convention=Base.metadata.naming_convention)
    for name in tables:
        cloned = Base.metadata.tables[f"{BUSINESS_SCHEMA}.{name}"].to_metadata(metadata)
        if name == "employees" and "c7d2916ae4f0" not in revisions:
            cloned.constraints.remove(next(item for item in cloned.constraints
                                           if item.name == "ck_employees_capacity_lock_guard"))
            cloned._columns.remove(cloned.c.capacity_lock_guard)
    monkeypatch.setattr(Base, "metadata", metadata)


def test_disposable_first_business_migration(permanent_migration_config, tmp_path, monkeypatch):
    config = permanent_migration_config
    historical_migration_view(config, tmp_path, monkeypatch, (REVISION,), BUSINESS_TABLES)
    before = protected_inventory()
    assert business_inventory() == []

    command.upgrade(config, REVISION)
    config.cmd_opts.x = []
    assert_permanent_revision(config, before)
    verify_business_constraints()
    verify_business_permissions()

    config.cmd_opts.x = ["apply=true"]
    command.downgrade(config, "base")
    assert business_inventory() == [("alembic_version",)]
    assert protected_inventory() == before
    with connect_disposable(MIGRATOR) as migrator:
        assert migrator.execute("SELECT version_num FROM clientlaunch.alembic_version").fetchall() == []

    command.upgrade(config, REVISION)
    config.cmd_opts.x = []
    assert_permanent_revision(config, before)
    verify_business_permissions()


def test_disposable_manager_authorization(permanent_migration_config, monkeypatch):
    assert business_inventory() == []
    command.upgrade(permanent_migration_config, REVISION)
    users = (AuthenticatedIdentity(uuid4()), AuthenticatedIdentity(uuid4()))
    organizations = (uuid4(), uuid4())
    profiles = (uuid4(), uuid4())
    clients = (uuid4(), uuid4())
    unlinked_profile = uuid4()

    with connect_disposable(MIGRATOR) as migrator:
        for i, (identity, org, profile, client) in enumerate(zip(users, organizations, profiles, clients), start=1):
            migrator.execute(
                "INSERT INTO clientlaunch.organizations (id, slug, name, time_zone) VALUES (%s, %s, %s, 'UTC')",
                (org, f"synthetic-auth-{i}", f"Synthetic Organization {i}"),
            )
            migrator.execute(
                "INSERT INTO clientlaunch.profiles (id, organization_id, auth_user_id, display_name) VALUES (%s, %s, %s, %s)",
                (profile, org, identity.auth_user_id, f"Synthetic Manager {i}"),
            )
            migrator.execute(
                "INSERT INTO clientlaunch.clients (id, organization_id, code, name) VALUES (%s, %s, 'AUTH-1', %s)",
                (client, org, f"Synthetic Client {i}"),
            )
        migrator.execute(
            "INSERT INTO clientlaunch.profiles (id, organization_id, display_name) VALUES (%s, %s, 'Unlinked Profile')",
            (unlinked_profile, organizations[0]),
        )

    monkeypatch.setattr(runtime_db, "business_database_url", lambda _settings, *, purpose: disposable_url(RUNTIME))
    runtime = runtime_db.RuntimeDatabase(Settings(_env_file=None))
    try:
        sessions = runtime.session_factory()
        for i, (identity, org, profile, client) in enumerate(zip(users, organizations, profiles, clients)):
            with sessions() as session:
                assert session.scalar(text("SELECT current_user")) == RUNTIME
                manager = resolve_manager_context(session, identity)
                assert manager == ManagerContext(
                    auth_user_id=identity.auth_user_id, profile_id=profile, organization_id=org,
                    display_name=f"Synthetic Manager {i + 1}", role="manager", organization_name=f"Synthetic Organization {i + 1}",
                )
                scoped_clients = select(Client.id).where(Client.organization_id == manager.organization_id)
                assert session.scalars(scoped_clients).all() == [client]
                assert session.scalar(scoped_clients.where(Client.id == client)) == client
                assert session.scalar(scoped_clients.where(Client.id == clients[1 - i])) is None

        with connect_disposable(MIGRATOR) as migrator:
            migrator.execute("UPDATE clientlaunch.profiles SET is_active = false WHERE id = %s", (profiles[0],))
            migrator.execute("UPDATE clientlaunch.organizations SET is_active = false WHERE id = %s", (organizations[1],))

        for denied in (*users, AuthenticatedIdentity(uuid4()), AuthenticatedIdentity(unlinked_profile)):
            with sessions() as session:
                assert resolve_manager_context(session, denied) is None
        verify_business_permissions()
    finally:
        runtime.dispose()


@pytest.fixture
def disposable_seed_url(permanent_migration_config, monkeypatch):
    assert business_inventory() == []
    command.upgrade(permanent_migration_config, seed_nexora.SEED_REVISION)
    # The disposable loopback service has no TLS. All SQL guards and seed logic still run.
    monkeypatch.setattr(seed_nexora, "verify_tls", lambda _connection: None)
    return disposable_url(MIGRATOR)


def seed_counts(role=RUNTIME):
    with connect_disposable(role) as connection:
        return {
            table: connection.execute(sql.SQL("SELECT count(*) FROM {}").format(
                sql.Identifier(BUSINESS_SCHEMA, table),
            )).fetchone()[0]
            for table in BUSINESS_TABLES
        }


def protected_seed_snapshot():
    with connect_disposable(ADMIN) as admin:
        sentinels = {
            schema: admin.execute(sql.SQL("SELECT id FROM {} ORDER BY id").format(
                sql.Identifier(schema, "ci_parent"),
            )).fetchall()
            for schema in PROTECTED_SCHEMAS
        }
    return protected_inventory(), sentinels


def test_disposable_nexora_seed_and_conflict(disposable_seed_url):
    protected_before = protected_seed_snapshot()
    expected_counts = {"organizations": 1, "clients": 5, "employees": 20, "skills": 25, "employee_skills": 80}
    preview = seed_nexora.run_seed(disposable_seed_url, NEXORA, apply=False)
    assert {plan.table.name: len(plan.missing) for plan in preview} == expected_counts
    assert all(not plan.existing and not plan.conflicts for plan in preview)
    assert seed_counts() == dict.fromkeys(BUSINESS_TABLES, 0)

    applied = seed_nexora.run_seed(disposable_seed_url, NEXORA, apply=True)
    assert {plan.table.name: len(plan.missing) for plan in applied} == expected_counts
    assert seed_counts() == {**expected_counts, "profiles": 0}
    assert business_inventory() == sorted((table,) for table in (*BUSINESS_TABLES, "alembic_version"))

    with connect_disposable(RUNTIME) as runtime:
        assert runtime.execute("SELECT session_user, current_user").fetchone() == (RUNTIME, RUNTIME)
        org_id, slug, name, zone, active = runtime.execute(
            "SELECT id, slug, name, time_zone, is_active FROM clientlaunch.organizations"
        ).fetchone()
        assert (slug, name, zone, active) == ("nexora-technologies", "Nexora Technologies", "Asia/Colombo", True)
        assert set(runtime.execute(
            "SELECT organization_id, code, name, contact_name, contact_email, contact_verified_at, is_active "
            "FROM clientlaunch.clients"
        ).fetchall()) == {
            (org_id, client.code, client.name, client.contact_name, client.contact_email, None, True)
            for client in NEXORA.clients
        }
        assert set(runtime.execute(
            "SELECT organization_id, code, display_name, weekly_capacity_minutes, is_active "
            "FROM clientlaunch.employees"
        ).fetchall()) == {(org_id, emp.code, emp.name, emp.weekly_minutes, True) for emp in NEXORA.employees}
        assert set(runtime.execute("SELECT organization_id, slug, name FROM clientlaunch.skills").fetchall()) == {
            (org_id, slug, name) for slug, name in NEXORA.skills
        }
        assert set(runtime.execute(
            "SELECT links.organization_id, employees.code, skills.slug FROM clientlaunch.employee_skills AS links "
            "JOIN clientlaunch.employees AS employees ON (employees.organization_id, employees.id) "
            "= (links.organization_id, links.employee_id) "
            "JOIN clientlaunch.skills AS skills ON (skills.organization_id, skills.id) "
            "= (links.organization_id, links.skill_id)"
        ).fetchall()) == {(org_id, emp.code, slug) for emp in NEXORA.employees for slug in emp.skills}
    verify_business_permissions()

    rerun = seed_nexora.run_seed(disposable_seed_url, NEXORA, apply=True)
    assert {plan.table.name: plan.existing for plan in rerun} == expected_counts
    assert all(not plan.missing and not plan.conflicts for plan in rerun)
    assert seed_counts() == {**expected_counts, "profiles": 0}

    with connect_disposable(MIGRATOR) as migrator:
        # A separate missing record must remain missing after a conflict.
        migrator.execute("DELETE FROM clientlaunch.clients WHERE code = 'CLT-005'")
        migrator.execute("UPDATE clientlaunch.employees SET weekly_capacity_minutes = 2300 WHERE code = 'EMP-001'")
    conflict = {plan.table.name: plan for plan in seed_nexora.run_seed(disposable_seed_url, NEXORA, apply=True)}
    assert conflict["employees"].conflicts == ["EMP-001"]
    assert len(conflict["clients"].missing) == 1
    assert seed_counts() == {**expected_counts, "clients": 4, "profiles": 0}
    with connect_disposable(RUNTIME) as runtime:
        assert runtime.execute(
            "SELECT weekly_capacity_minutes FROM clientlaunch.employees WHERE code = 'EMP-001'"
        ).fetchone() == (2300,)
    assert protected_seed_snapshot() == protected_before


def test_disposable_nexora_seed_rolls_back_on_late_insert_error(disposable_seed_url):
    protected_before = protected_seed_snapshot()
    with connect_disposable(MIGRATOR) as migrator:
        migrator.execute("ALTER TABLE clientlaunch.employee_skills ADD CONSTRAINT ci_reject_seed CHECK (false)")

    with pytest.raises(IntegrityError) as failed:
        seed_nexora.run_seed(disposable_seed_url, NEXORA, apply=True)
    assert failed.value.orig.sqlstate == "23514"
    assert failed.value.orig.diag.constraint_name == "ci_reject_seed"
    assert seed_counts() == dict.fromkeys(BUSINESS_TABLES, 0)
    assert protected_seed_snapshot() == protected_before


@pytest.fixture
def seeded_manager_url(disposable_seed_url, monkeypatch):
    plans = seed_nexora.run_seed(disposable_seed_url, NEXORA, apply=True)
    assert not any(plan.conflicts for plan in plans)
    assert sum(len(plan.missing) for plan in plans) == 131
    monkeypatch.setattr(provision_manager, "verify_tls", lambda _connection: None)
    monkeypatch.setattr(runtime_db, "business_database_url", lambda _settings, *, purpose: disposable_url(RUNTIME))
    return disposable_seed_url


def seeded_rows_snapshot():
    with connect_disposable(RUNTIME) as runtime:
        return {
            table: runtime.execute(sql.SQL("SELECT * FROM {} ORDER BY 1, 2, 3").format(
                sql.Identifier(BUSINESS_SCHEMA, table),
            )).fetchall()
            for table in BUSINESS_TABLES if table != "profiles"
        }


def test_disposable_provision_manager_on_seeded_database(seeded_manager_url):
    seeded = seeded_rows_snapshot()
    protected = protected_seed_snapshot()
    org_id = seeded["organizations"][0][0]
    identity = AuthenticatedIdentity(uuid4())
    name = "Synthetic Nexora Manager"

    preview = provision_manager.provision_profile(seeded_manager_url, identity, name, apply=False)
    assert preview == provision_manager.ProvisionedManager(org_id, None)
    assert seed_counts()["profiles"] == 0
    inserted = provision_manager.provision_profile(seeded_manager_url, identity, name, apply=True)
    assert inserted.inserted and inserted.profile_id is not None and inserted.organization_id == org_id
    for apply in (False, True):
        assert provision_manager.provision_profile(seeded_manager_url, identity, name, apply=apply) == (
            provision_manager.ProvisionedManager(org_id, inserted.profile_id)
        )
    with pytest.raises(provision_manager.ManagerError, match="conflicts"):
        provision_manager.provision_profile(seeded_manager_url, identity, "Different Manager Name", apply=True)
    with pytest.raises(provision_manager.ManagerError, match="conflicts"):
        provision_manager.provision_profile(seeded_manager_url, AuthenticatedIdentity(uuid4()), name, apply=True)

    assert seed_counts()["profiles"] == 1
    runtime = runtime_db.RuntimeDatabase(Settings(_env_file=None))
    try:
        with runtime.session_factory()() as session:
            assert session.scalar(text("SELECT session_user")) == RUNTIME
            assert resolve_manager_context(session, identity) == ManagerContext(
                auth_user_id=identity.auth_user_id, profile_id=inserted.profile_id, organization_id=org_id,
                display_name=name, role="manager", organization_name=NEXORA.organization.name,
            )
        with connect_disposable(RUNTIME) as reader:
            with pytest.raises(errors.InsufficientPrivilege), reader.transaction():
                reader.execute("UPDATE clientlaunch.profiles SET is_active = false")
        verify_business_permissions()
    finally:
        runtime.dispose()
    assert seeded_rows_snapshot() == seeded
    assert protected_seed_snapshot() == protected


def test_disposable_provision_manager_rolls_back_and_serializes_competing_inserts(seeded_manager_url):
    before = seeded_rows_snapshot()
    intended = AuthenticatedIdentity(uuid4())
    competitor = AuthenticatedIdentity(uuid4())
    with connect_disposable(MIGRATOR) as migrator:
        migrator.execute("ALTER TABLE clientlaunch.profiles ADD CONSTRAINT ci_reject_link CHECK (false)")
    with pytest.raises(IntegrityError) as failed:
        provision_manager.provision_profile(seeded_manager_url, intended, "Synthetic Manager", apply=True)
    assert failed.value.orig.diag.constraint_name == "ci_reject_link"
    assert seed_counts()["profiles"] == 0
    with connect_disposable(MIGRATOR) as migrator:
        migrator.execute("ALTER TABLE clientlaunch.profiles DROP CONSTRAINT ci_reject_link")

    start = Barrier(2, timeout=5)

    def race(identity):
        start.wait()
        try:
            return provision_manager.provision_profile(seeded_manager_url, identity, "Synthetic Manager", apply=True)
        except provision_manager.ManagerError as error:
            assert "conflicts" in str(error)
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = list(pool.map(race, (intended, competitor), timeout=20))
    assert sum(result is not None and result.inserted for result in attempts) == 1
    with connect_disposable(RUNTIME) as reader:
        profiles = reader.execute("SELECT organization_id, auth_user_id, role, is_active FROM clientlaunch.profiles").fetchall()
    assert len(profiles) == 1
    winner = intended if attempts[0] is not None else competitor
    assert profiles == [(before["organizations"][0][0], winner.auth_user_id, "manager", True)]
    assert seeded_rows_snapshot() == before


def test_disposable_business_endpoints_isolate_two_organizations(seeded_manager_url, monkeypatch):
    nexora_identity = AuthenticatedIdentity(uuid4())
    other_identity = AuthenticatedIdentity(uuid4())
    inactive_identity = AuthenticatedIdentity(uuid4())
    unlinked_identity = AuthenticatedIdentity(uuid4())
    nexora = provision_manager.provision_profile(seeded_manager_url, nexora_identity, "Synthetic Manager", apply=True)
    fixture_client_id, fixture_employee_id, fixture_inactive_employee_id = uuid4(), uuid4(), uuid4()
    with connect_disposable(MIGRATOR) as migrator:
        other_org = migrator.execute(
            "INSERT INTO clientlaunch.organizations (slug, name, time_zone) VALUES ('other-directory', 'Other Directory', 'UTC') RETURNING id"
        ).fetchone()[0]
        for identity, active in [(other_identity, True), (inactive_identity, False)]:
            migrator.execute(
                "INSERT INTO clientlaunch.profiles (organization_id, auth_user_id, display_name, is_active) "
                "VALUES (%s, %s, 'Synthetic Directory Manager', %s)", (other_org, identity.auth_user_id, active),
            )
        for client_id, code, active in [(fixture_client_id, "CLT-001", True), (uuid4(), "CLT-002", False)]:
            migrator.execute(
                "INSERT INTO clientlaunch.clients (id, organization_id, code, name, is_active) "
                "VALUES (%s, %s, %s, 'Other Client', %s)", (client_id, other_org, code, active),
            )
        for employee_id, code, active in [
            (fixture_employee_id, "EMP-001", True), (fixture_inactive_employee_id, "EMP-002", False),
        ]:
            migrator.execute(
                "INSERT INTO clientlaunch.employees (id, organization_id, code, display_name, weekly_capacity_minutes, is_active) "
                "VALUES (%s, %s, %s, 'Other Employee', 1500, %s)", (employee_id, other_org, code, active),
            )
        for slug, name in [("python", "Python"), ("other-only", "Other Skill")]:
            skill_id = migrator.execute(
                "INSERT INTO clientlaunch.skills (organization_id, slug, name) VALUES (%s, %s, %s) RETURNING id",
                (other_org, slug, name),
            ).fetchone()[0]
            migrator.execute(
                "INSERT INTO clientlaunch.employee_skills (organization_id, employee_id, skill_id) VALUES (%s, %s, %s)",
                (other_org, fixture_employee_id, skill_id),
            )

    before = seeded_rows_snapshot()
    protected = protected_seed_snapshot()
    identities = {
        "synthetic-nexora": nexora_identity, "synthetic-other": other_identity,
        "synthetic-unlinked": unlinked_identity, "synthetic-inactive": inactive_identity,
    }

    async def verify_fixture_identity(_settings, token):
        if token not in identities:
            raise InvalidAccessToken("Unknown disposable fixture token.")
        return identities[token]

    monkeypatch.setattr(authentication, "verify_access_token", verify_fixture_identity)
    nexora_headers = {"Authorization": "Bearer synthetic-nexora", "X-Organization-ID": str(other_org)}
    other_headers = {"Authorization": "Bearer synthetic-other"}

    with TestClient(create_app(Settings(_env_file=None))) as http:
        def get(path, headers, *, status=200, **params):
            response = http.get(f"/api/v1{path}", headers=headers, params=params)
            assert response.status_code == status
            if status in (200, 404):
                assert response.headers["cache-control"] == "no-store"
            return response.json()

        nexora_clients = get("/clients", nexora_headers, organization_id=str(other_org))["items"]
        nexora_employees = get("/employees", nexora_headers)["items"]
        nexora_skills = get("/skills", nexora_headers, limit=100)["items"]
        assert {row["id"] for row in nexora_clients} == {str(row[0]) for row in before["clients"] if row[1] == nexora.organization_id}
        assert {row["id"] for row in nexora_employees} == {str(row[0]) for row in before["employees"] if row[1] == nexora.organization_id}
        assert {row["id"] for row in nexora_skills} == {str(row[0]) for row in before["skills"] if row[1] == nexora.organization_id}

        first_page = get("/employees", nexora_headers, limit=3)
        assert first_page == {"items": nexora_employees[:3], "limit": 3, "offset": 0, "has_more": True}
        assert get("/employees", nexora_headers, limit=3, offset=3)["items"] == nexora_employees[3:6]
        nexora_client = next(row for row in nexora_clients if row["code"] == NEXORA.clients[0].code)
        assert get(f"/clients/{nexora_client['id']}", nexora_headers) == nexora_client
        nexora_employee = next(row for row in nexora_employees if row["code"] == NEXORA.employees[0].code)
        nexora_detail = get(f"/employees/{nexora_employee['id']}", nexora_headers)
        skills_by_slug = {row["slug"]: row for row in nexora_skills}
        assert nexora_detail == {
            **nexora_employee, "skills": [skills_by_slug[slug] for slug in sorted(NEXORA.employees[0].skills)],
        }

        assert [row["id"] for row in get("/clients", other_headers)["items"]] == [str(fixture_client_id)]
        assert sorted(row["is_active"] for row in get("/clients", other_headers, include_inactive="true")["items"]) == [False, True]
        assert get(f"/clients/{fixture_client_id}", other_headers)["contact_email"] is None
        assert [row["id"] for row in get("/employees", other_headers)["items"]] == [str(fixture_employee_id)]
        assert {row["id"] for row in get("/employees", other_headers, include_inactive="true")["items"]} == {
            str(fixture_employee_id), str(fixture_inactive_employee_id),
        }
        assert get(f"/employees/{fixture_inactive_employee_id}", other_headers)["is_active"] is False
        other_skills = get("/skills", other_headers)["items"]
        assert [row["slug"] for row in other_skills] == ["other-only", "python"]
        assert get(f"/employees/{fixture_employee_id}", other_headers)["skills"] == other_skills

        for resource, nexora_id, foreign_id in [
            ("clients", nexora_client["id"], fixture_client_id), ("employees", nexora_employee["id"], fixture_employee_id),
        ]:
            missing = get(f"/{resource}/{uuid4()}", nexora_headers, status=404)
            assert get(f"/{resource}/{foreign_id}", nexora_headers, status=404) == missing
            assert get(f"/{resource}/{nexora_id}", other_headers, status=404) == missing
        for token in ("synthetic-unlinked", "synthetic-inactive"):
            for resource in ("clients", "employees", "skills"):
                get(f"/{resource}", {"Authorization": f"Bearer {token}"}, status=403)

    verify_business_permissions()
    assert seeded_rows_snapshot() == before
    assert protected_seed_snapshot() == protected


def protected_grants_snapshot():
    with connect_disposable(ADMIN) as admin:
        return admin.execute(
            "SELECT nspname, 'schema', ''::text, nspowner, nspacl::text FROM pg_namespace WHERE nspname = ANY(%(schemas)s) "
            "UNION ALL SELECT n.nspname, 'relation', c.relname::text, c.relowner, c.relacl::text "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = ANY(%(schemas)s) "
            "UNION ALL SELECT n.nspname, 'routine', p.proname || '(' || pg_get_function_identity_arguments(p.oid) || ')', "
            "p.proowner, p.proacl::text FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname = ANY(%(schemas)s) ORDER BY 1, 2, 3, 4, 5",
            {"schemas": list(PROTECTED_SCHEMAS)},
        ).fetchall()


def assert_document_table_access():
    with connect_disposable(ADMIN) as db:
        for table in ("documents", "document_versions"):
            qualified = f"{BUSINESS_SCHEMA}.{table}"
            assert db.execute(
                "SELECT pg_get_userbyid(c.relowner), EXISTS ("
                "SELECT FROM aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) acl WHERE acl.grantee = 0"
                ") FROM pg_class c WHERE c.oid = %s::regclass", (qualified,),
            ).fetchone() == (MIGRATOR, False)
            assert db.execute(
                "SELECT NOT EXISTS (SELECT FROM pg_attribute a CROSS JOIN LATERAL aclexplode(a.attacl) acl "
                "WHERE a.attrelid = %s::regclass AND acl.grantee = 0)", (qualified,),
            ).fetchone() == (True,)
            for role in API_ROLES:
                assert db.execute(
                    "SELECT has_table_privilege(%s, %s, "
                    "'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER, MAINTAIN'), "
                    "has_any_column_privilege(%s, %s, 'SELECT, INSERT, UPDATE, REFERENCES')",
                    (role, qualified, role, qualified),
                ).fetchone() == (False, False)


def test_disposable_document_migration_preserves_existing_data(
    seeded_manager_url, permanent_migration_config, tmp_path, monkeypatch,
):
    config = permanent_migration_config
    historical_migration_view(config, tmp_path, monkeypatch, (REVISION, DOCUMENT_REVISION), DOCUMENT_TABLES)
    protected = protected_seed_snapshot()
    protected_grants = protected_grants_snapshot()
    seeded = seeded_rows_snapshot()
    assert sum(map(len, seeded.values())) == 131
    org_id = seeded["organizations"][0][0]
    identity = AuthenticatedIdentity(uuid4())
    display_name = "Synthetic Manager"
    manager = provision_manager.provision_profile(seeded_manager_url, identity, display_name, apply=True)
    assert manager.inserted and manager.organization_id == org_id and manager.profile_id is not None
    profile = manager.profile_id
    with connect_disposable(MIGRATOR) as db:
        other_org = db.execute(
            "INSERT INTO clientlaunch.organizations (slug, name, time_zone) "
            "VALUES ('other-docs', 'Other Docs', 'UTC') RETURNING id"
        ).fetchone()[0]
        before_profiles = db.execute("SELECT * FROM clientlaunch.profiles ORDER BY id").fetchall()
    before = seeded_rows_snapshot()
    config.cmd_opts.x = ["apply=true"]
    command.upgrade(config, DOCUMENT_REVISION)
    config.cmd_opts.x = []
    command.current(config, check_heads=True)
    command.check(config)
    with connect_disposable(MIGRATOR) as db:
        assert db.execute("SELECT version_num FROM clientlaunch.alembic_version").fetchall() == [(DOCUMENT_REVISION,)]
    assert business_inventory() == sorted((name,) for name in (*BUSINESS_TABLES, "alembic_version", "documents", "document_versions"))
    assert protected_seed_snapshot() == protected
    assert protected_grants_snapshot() == protected_grants
    assert_document_table_access()
    with connect_disposable(RUNTIME) as db:
        assert db.execute("SELECT count(*) FROM clientlaunch.documents").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM clientlaunch.document_versions").fetchone() == (0,)

    plans = seed_nexora.run_seed(seeded_manager_url, NEXORA, apply=False)
    assert sum(plan.existing for plan in plans) == 131
    assert all(not plan.missing and not plan.conflicts for plan in plans)
    assert provision_manager.provision_profile(seeded_manager_url, identity, display_name, apply=False) == (
        provision_manager.ProvisionedManager(org_id, profile)
    )
    assert seeded_rows_snapshot() == before
    # Corrupt only the disposable version metadata and restore it before any Alembic calls.
    try:
        with connect_disposable(MIGRATOR) as db:
            db.execute("INSERT INTO clientlaunch.alembic_version (version_num) VALUES (%s)", (REVISION,))
        with pytest.raises(seed_nexora.SeedError, match="exactly one reviewed compatible"):
            seed_nexora.run_seed(seeded_manager_url, NEXORA, apply=False)
        with pytest.raises(provision_manager.ManagerError, match="exactly one reviewed compatible"):
            provision_manager.provision_profile(seeded_manager_url, identity, display_name, apply=False)
    finally:
        with connect_disposable(MIGRATOR) as db:
            db.execute("DELETE FROM clientlaunch.alembic_version WHERE version_num = %s", (REVISION,))

    document_insert = (
        "INSERT INTO clientlaunch.documents (organization_id, kind, title, created_by) "
        "VALUES (%s, %s, 'Synthetic SOW', %s) RETURNING id"
    )
    version_insert = (
        "INSERT INTO clientlaunch.document_versions "
        "(organization_id, document_id, kind, version_no, bucket, object_key, sha256, byte_size, "
        "status, page_count, processing_token, error_code, embedding_model, embedding_dimensions, embedding_format, is_active) "
        "VALUES (%(org)s, %(document)s, %(kind)s, %(version)s, 'fixture-bucket', %(object)s, %(sha)s, %(size)s, "
        "%(status)s, %(pages)s, %(token)s, %(error)s, %(model)s, %(dimensions)s, %(format)s, %(active)s)"
    )
    with connect_disposable(MIGRATOR) as db:
        with pytest.raises(errors.ForeignKeyViolation), db.transaction():
            db.execute(document_insert, (other_org, "sow", profile))
        document = db.execute(document_insert, (org_id, "sow", profile)).fetchone()[0]
        knowledge = db.execute(document_insert, (org_id, "knowledge", profile)).fetchone()[0]
        sow = {
            "org": org_id, "document": document, "kind": "sow", "version": 1, "object": "synthetic-sow/v1",
            "sha": "a" * 64, "size": 10, "status": "parsed", "pages": 1, "token": None, "error": None,
            "model": None, "dimensions": None, "format": None, "active": False,
        }
        db.execute(version_insert, sow)
        for changes, violation in [
            ({"org": other_org}, errors.ForeignKeyViolation),
            ({"document": knowledge}, errors.ForeignKeyViolation),
            ({"object": sow["object"]}, errors.UniqueViolation),
            ({"version": 1}, errors.UniqueViolation),
            ({"sha": "A" * 64}, errors.CheckViolation),
            ({"pages": None}, errors.CheckViolation),
            ({"status": "processing"}, errors.CheckViolation),
            ({"status": "failed"}, errors.CheckViolation),
            ({"active": True}, errors.CheckViolation),
            ({"model": "synthetic"}, errors.CheckViolation),
        ]:
            with pytest.raises(violation), db.transaction():
                db.execute(version_insert, {**sow, "version": 2, "object": "other-fixture", **changes})
        indexed = {**sow, "document": knowledge, "kind": "knowledge", "object": "synthetic-knowledge/v1",
                   "status": "indexed", "model": "synthetic", "dimensions": 768, "format": "fixture", "active": True}
        db.execute(version_insert, indexed)
        with pytest.raises(errors.UniqueViolation), db.transaction():
            db.execute(version_insert, {**indexed, "version": 2, "object": "synthetic-knowledge/v2"})

    with connect_disposable(RUNTIME) as db:
        assert db.execute("SELECT count(*) FROM clientlaunch.documents").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM clientlaunch.document_versions").fetchone() == (2,)
        for table in ("documents", "document_versions"):
            qualified = f"clientlaunch.{table}"
            assert db.execute(
                "SELECT has_table_privilege(%s, 'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER, MAINTAIN, SELECT WITH GRANT OPTION')",
                (qualified,),
            ).fetchone() == (False,)
            with pytest.raises(errors.InsufficientPrivilege), db.transaction():
                db.execute(sql.SQL("DELETE FROM {}").format(sql.Identifier(BUSINESS_SCHEMA, table)))

    config.cmd_opts.x = ["apply=true"]
    command.downgrade(config, REVISION)
    assert business_inventory() == sorted((name,) for name in (*BUSINESS_TABLES, "alembic_version"))
    assert seeded_rows_snapshot() == before
    assert protected_seed_snapshot() == protected
    assert protected_grants_snapshot() == protected_grants
    command.upgrade(config, DOCUMENT_REVISION)
    with connect_disposable(RUNTIME) as db:
        assert db.execute("SELECT count(*) FROM clientlaunch.documents").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM clientlaunch.document_versions").fetchone() == (0,)
        assert db.execute("SELECT * FROM clientlaunch.profiles ORDER BY id").fetchall() == before_profiles
    assert seeded_rows_snapshot() == before and protected_seed_snapshot() == protected
    assert protected_grants_snapshot() == protected_grants
    assert_document_table_access()


def test_disposable_document_upload_grants_and_runtime_transitions(
    seeded_manager_url, permanent_migration_config, tmp_path, monkeypatch,
):
    config = permanent_migration_config
    historical_migration_view(config, tmp_path, monkeypatch,
                              (REVISION, DOCUMENT_REVISION, UPLOAD_REVISION), DOCUMENT_TABLES)
    identity, other = AuthenticatedIdentity(uuid4()), AuthenticatedIdentity(uuid4())
    profile = provision_manager.provision_profile(seeded_manager_url, identity, "Synthetic Manager", apply=True)
    with connect_disposable(MIGRATOR) as db:
        other_org = db.execute(
            "INSERT INTO clientlaunch.organizations (slug,name,time_zone) "
            "VALUES ('other-upload','Other Upload','UTC') RETURNING id"
        ).fetchone()[0]
        db.execute(
            "INSERT INTO clientlaunch.profiles (organization_id, auth_user_id, display_name) "
            "VALUES (%s,%s,'Other Manager')", (other_org, other.auth_user_id),
        )
        profiles_before = db.execute("SELECT * FROM clientlaunch.profiles ORDER BY id").fetchall()
    business_before = seeded_rows_snapshot()
    protected_before = protected_seed_snapshot(), protected_grants_snapshot()

    command.upgrade(config, DOCUMENT_REVISION)
    command.upgrade(config, UPLOAD_REVISION)
    assert_document_table_access()
    config.cmd_opts.x = []
    original_stdout, config.stdout = config.stdout, StringIO()
    try:
        command.current(config, check_heads=True, verbose=True)
        report = config.stdout.getvalue()
        assert f"Rev: {UPLOAD_REVISION} (head)" in report
        assert "Current revision(s) for the verified database:" in report
        assert "postgresql" not in report and "127.0.0.1" not in report and MIGRATOR not in report
    finally:
        config.stdout = original_stdout
    command.check(config)
    assert sum(plan.existing for plan in seed_nexora.run_seed(seeded_manager_url, NEXORA, apply=False)) == 131
    assert provision_manager.provision_profile(seeded_manager_url, identity, "Synthetic Manager", apply=False).profile_id == profile.profile_id

    objects = {}

    class FakeStorage:
        async def download(self, key):
            return objects.get(key)

        async def upload(self, key, data):
            assert key not in objects
            objects[key] = data

    @asynccontextmanager
    async def open_storage(_settings):
        yield FakeStorage()

    auth_calls = []

    async def verify(_settings, token):
        pool = app.state.runtime_database.session_factory().kw["bind"].pool
        assert pool.checkedout() == 0, "Remote verification must run outside the runtime database transaction."
        auth_calls.append(token)
        identities = {"first": identity, "other": other}
        if token not in identities:
            raise InvalidAccessToken("Unknown synthetic identity.")
        return identities[token]

    monkeypatch.setattr(document_processing, "open_document_storage", open_storage)
    monkeypatch.setattr(authentication, "verify_access_token", verify)
    app = create_app(Settings(_env_file=None))
    path = "/api/v1/documents"
    pdf = synthetic_pdf("Synthetic upload")
    with TestClient(app) as client:
        headers = {"Authorization": "Bearer first", "Idempotency-Key": str(uuid4())}
        foreign_headers = {"Authorization": "Bearer other", "Idempotency-Key": str(uuid4())}
        files = {"file": ("synthetic.pdf", pdf, "application/pdf")}
        result = client.post(path, headers=headers, files=files, data={"title": "Synthetic SOW"})
        assert result.status_code == 201, result.text
        assert result.json()["version"]["status"] == "parsed"
        assert auth_calls == ["first"] * 5
        document = UUID(result.json()["document_id"])
        own = client.get(f"{path}/{document}", headers=headers)
        assert own.status_code == 200 and own.json()["versions"] == [result.json()["version"]]
        missing = client.get(f"{path}/{uuid4()}", headers=foreign_headers)
        foreign = client.get(f"{path}/{document}", headers=foreign_headers)
        rejected = client.post(f"{path}/{document}/versions", headers=foreign_headers, files=files)
        assert missing.status_code == foreign.status_code == rejected.status_code == 404
        assert missing.json() == foreign.json() == rejected.json()
        assert client.get(path, headers=foreign_headers).json()["items"] == []
        assert len(objects) == 1 and next(iter(objects)).organization_id == profile.organization_id

        database = app.state.runtime_database
        with database.session_factory()() as session:
            manager = resolve_manager_context(session, identity)
        assert manager is not None
        records = DocumentRecords(database, manager)
        ready = Barrier(2, timeout=5)

        def link_next(_index):
            upload = document_processing.upload_identity(manager, uuid4(), document, None, pdf)
            ready.wait()
            version, inserted = records.link(upload)
            assert inserted
            return upload.object, version

        with ThreadPoolExecutor(max_workers=2) as pool:
            linked = list(pool.map(link_next, range(2), timeout=15))
        assert sorted(version.version_no for _, version in linked) == [2, 3]
        key, version = linked[0]
        assert version.status == "uploaded"
        original, replacement = uuid4(), uuid4()
        assert records.claim(key, original)[1]
        assert not records.claim(key, replacement)[1]
        with connect_disposable(MIGRATOR) as db:
            db.execute("UPDATE clientlaunch.document_versions SET updated_at = now() - interval '3 minutes' WHERE id=%s",
                       (key.version_id,))
        assert records.claim(key, replacement)[1]
        with pytest.raises(DocumentError, match="processing_claim_lost"):
            records.finalize(key, original, 1, None)
        with pytest.raises(DocumentError, match="processing_claim_lost"):
            records.release_claim(key, original)
        with connect_disposable(MIGRATOR) as db:
            db.execute("UPDATE clientlaunch.profiles SET is_active=false WHERE id=%s", (profile.profile_id,))
        try:
            with pytest.raises(DocumentError, match="application_access_denied"):
                records.claim(linked[1][0], uuid4())
            with pytest.raises(DocumentError, match="application_access_denied"):
                records.release_claim(key, replacement)
        finally:
            with connect_disposable(MIGRATOR) as db:
                db.execute("UPDATE clientlaunch.profiles SET is_active=true WHERE id=%s", (profile.profile_id,))
        assert records.finalize(key, replacement, 1, None).status == "parsed"

        nonce = uuid4()
        upload = document_processing.upload_identity(manager, nonce, document, None, pdf)
        append = f"{path}/{document}/versions"
        retry_headers = {**headers, "Idempotency-Key": str(nonce)}

        def version_snapshot():
            with connect_disposable(RUNTIME) as db:
                return db.execute(
                    "SELECT status, processing_token, page_count, error_code, organization_id, document_id, "
                    "version_no, bucket, object_key, sha256, byte_size, created_at "
                    "FROM clientlaunch.document_versions WHERE id=%s", (upload.object.version_id,),
                ).fetchone()

        def parser_busy(data):
            assert data == pdf
            snapshots.append(version_snapshot())
            raise PdfParseError(PdfErrorCode.PARSER_BUSY)

        snapshots = []
        with monkeypatch.context() as parser_patch:
            parser_patch.setattr(document_processing, "parse_pdf", parser_busy)
            busy = client.post(append, headers=retry_headers, files=files)
        assert busy.status_code == 503 and busy.json() == {"detail": {"code": "parser_busy"}}
        assert busy.headers["retry-after"] == "1"
        [(status, token, page_count, error_code, *metadata)] = snapshots
        assert status == "processing" and token and page_count is error_code is None
        assert version_snapshot() == ("uploaded", None, None, None, *metadata)
        with pytest.raises(DocumentError, match="processing_claim_lost"):
            records.release_claim(upload.object, token)

        recovered = client.post(append, headers=retry_headers, files=files, params={"reconcile_only": True})
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["version"]["id"] == str(upload.object.version_id)
        assert version_snapshot() == ("parsed", None, 1, None, *metadata)
        assert len(objects) == 2 and objects[upload.object] == pdf
        detail = client.get(f"{path}/{document}", headers=headers)
        assert [row["version_no"] for row in detail.json()["versions"]] == [4, 3, 2, 1]

    def runtime_grants(table):
        with connect_disposable(RUNTIME) as db:
            qualified = f"clientlaunch.{table}"
            assert db.execute(
                "SELECT has_table_privilege(%s,'SELECT'), has_table_privilege(%s,"
                "'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN,SELECT WITH GRANT OPTION'), "
                "has_schema_privilege('clientlaunch','CREATE')", (qualified, qualified),
            ).fetchone() == (True, False, False)
            rows = db.execute(
                "SELECT attname, has_column_privilege(attrelid,attnum,'INSERT'), "
                "has_column_privilege(attrelid,attnum,'UPDATE') "
                "FROM pg_attribute WHERE attrelid=%s::regclass AND attnum>0 AND NOT attisdropped", (qualified,),
            ).fetchall()
        return {name for name, insert, _ in rows if insert}, {name for name, _, update in rows if update}

    expected = {
        "documents": ({"id", "organization_id", "kind", "title", "created_by"}, set()),
        "document_versions": (
            {"id", "organization_id", "document_id", "kind", "version_no", "bucket", "object_key", "sha256", "byte_size"},
            {"status", "processing_token", "page_count", "error_code", "updated_at"},
        ),
    }
    assert {table: runtime_grants(table) for table in expected} == expected
    with connect_disposable(RUNTIME) as db:
        for statement in (
            "UPDATE clientlaunch.document_versions SET object_key = 'changed'",
            "UPDATE clientlaunch.document_versions SET is_active = true",
            "UPDATE clientlaunch.documents SET title = 'changed'",
            "DELETE FROM clientlaunch.document_versions",
            "TRUNCATE clientlaunch.documents CASCADE",
            "ALTER TABLE clientlaunch.documents ADD COLUMN denied text",
            "UPDATE clientlaunch.employees SET code = 'denied'",
        ):
            with pytest.raises(errors.InsufficientPrivilege), db.transaction():
                db.execute(statement)
        versions_before = db.execute("SELECT * FROM clientlaunch.document_versions ORDER BY id").fetchall()

    config.cmd_opts.x = ["apply=true"]
    command.downgrade(config, DOCUMENT_REVISION)
    assert all(runtime_grants(table) == (set(), set()) for table in expected)
    with connect_disposable(RUNTIME) as db:
        assert db.execute("SELECT * FROM clientlaunch.document_versions ORDER BY id").fetchall() == versions_before
    command.upgrade(config, UPLOAD_REVISION)
    assert {table: runtime_grants(table) for table in expected} == expected
    assert_document_table_access()
    with connect_disposable(RUNTIME) as db:
        assert db.execute("SELECT * FROM clientlaunch.document_versions ORDER BY id").fetchall() == versions_before
        assert db.execute("SELECT * FROM clientlaunch.profiles ORDER BY id").fetchall() == profiles_before
    assert seeded_rows_snapshot() == business_before
    assert (protected_seed_snapshot(), protected_grants_snapshot()) == protected_before


def insert_contract_fixture_row(db, table, **values):
    columns = sql.SQL(", ").join(map(sql.Identifier, values))
    params = sql.SQL(", ").join(sql.Placeholder() for _ in values)
    return db.execute(
        sql.SQL("INSERT INTO {} ({}) VALUES ({}) RETURNING id").format(
            sql.Identifier(BUSINESS_SCHEMA, table), columns, params,
        ), tuple(values.values()),
    ).fetchone()[0]


def contract_scope(db, slug):
    organization = insert_contract_fixture_row(db, "organizations", slug=slug, name=slug, time_zone="UTC")
    client = insert_contract_fixture_row(db, "clients", organization_id=organization, code="CLIENT", name=slug)
    profile = insert_contract_fixture_row(db, "profiles", organization_id=organization, display_name="Synthetic Manager")
    sow = insert_contract_fixture_row(db, "documents", organization_id=organization, kind="sow",
                                      title="Synthetic SOW", created_by=profile)
    version = insert_contract_fixture_row(
        db, "document_versions", organization_id=organization, document_id=sow, kind="sow", version_no=1,
        bucket="synthetic-bucket", object_key=f"{slug}/sow.pdf", sha256="a" * 64, byte_size=100,
        status="parsed", page_count=1,
    )
    return {"organization_id": organization, "client_id": client, "created_by": profile, "sow_version_id": version}


@pytest.fixture
def contract_migration_base(permanent_migration_config):
    command.upgrade(permanent_migration_config, UPLOAD_REVISION)
    with connect_disposable(MIGRATOR) as db:
        first = contract_scope(db, "contract-first")
        second = contract_scope(db, "contract-second")
        knowledge = insert_contract_fixture_row(
            db, "documents", organization_id=first["organization_id"], kind="knowledge",
            title="Synthetic knowledge", created_by=first["created_by"],
        )
        knowledge_version = insert_contract_fixture_row(
            db, "document_versions", organization_id=first["organization_id"], document_id=knowledge,
            kind="knowledge", version_no=1, bucket="synthetic-bucket", object_key="first/knowledge.pdf",
            sha256="b" * 64, byte_size=100, embedding_model="synthetic", embedding_dimensions=768,
            embedding_format="synthetic",
        )
    return permanent_migration_config, first, second, knowledge_version


def existing_contract_data_snapshot():
    with connect_disposable(MIGRATOR) as db:
        return {
            table: db.execute(sql.SQL("SELECT * FROM {} ORDER BY 1, 2").format(
                sql.Identifier(BUSINESS_SCHEMA, table),
            )).fetchall()
            for table in DOCUMENT_TABLES
        }


def existing_contract_acl_snapshot():
    with connect_disposable(ADMIN) as db:
        return db.execute(
            "SELECT c.relname, c.relowner, c.relacl::text, a.attnum, a.attacl::text "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "JOIN pg_attribute a ON a.attrelid = c.oid "
            "WHERE n.nspname = 'clientlaunch' AND c.relname = ANY(%s) AND a.attnum > 0 ORDER BY 1, 4",
            (list(DOCUMENT_TABLES),),
        ).fetchall()


def contract_runtime_column_grants():
    with connect_disposable(ADMIN) as db:
        return set(db.execute("""
            SELECT c.relname, att.attname, acl.privilege_type, acl.is_grantable
            FROM pg_class c JOIN pg_attribute att ON att.attrelid=c.oid
            CROSS JOIN LATERAL aclexplode(att.attacl) acl
            WHERE c.relnamespace='clientlaunch'::regnamespace AND c.relname=ANY(%s)
              AND acl.grantee='clientlaunch_runtime'::regrole
        """, (list(CONTRACT_TABLES),)).fetchall())


def assert_contract_runtime_read_only():
    non_select = "INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER, MAINTAIN, SELECT WITH GRANT OPTION"
    with connect_disposable(RUNTIME) as db:
        assert db.execute("SELECT session_user, current_user").fetchone() == (RUNTIME, RUNTIME)
        assert db.execute("SELECT has_schema_privilege('clientlaunch','CREATE')").fetchone() == (False,)
        assert db.execute("SELECT has_table_privilege('clientlaunch.alembic_version','SELECT')").fetchone() == (False,)
        for table in CONTRACT_TABLES:
            qualified = f"clientlaunch.{table}"
            assert db.execute(
                "SELECT has_table_privilege(%s, 'SELECT'), has_table_privilege(%s, %s), "
                "has_any_column_privilege(%s, 'INSERT, UPDATE, REFERENCES')",
                (qualified, qualified, non_select, qualified),
            ).fetchone() == (True, False, False)
            identifier = sql.Identifier(BUSINESS_SCHEMA, table)
            db.execute(sql.SQL("SELECT * FROM {} LIMIT 1").format(identifier))
            for statement in ("INSERT INTO {} DEFAULT VALUES", "UPDATE {} SET id = id", "DELETE FROM {}", "TRUNCATE {}"):
                with pytest.raises(errors.InsufficientPrivilege), db.transaction():
                    db.execute(sql.SQL(statement).format(identifier))
    with connect_disposable(ADMIN) as db:
        for role in API_ROLES:
            assert db.execute("SELECT has_schema_privilege(%s, 'clientlaunch', 'USAGE, CREATE')",
                              (role,)).fetchone() == (False,)
            for table in CONTRACT_TABLES:
                qualified = f"clientlaunch.{table}"
                assert db.execute(
                    "SELECT has_table_privilege(%s, %s, %s), has_any_column_privilege(%s, %s, %s)",
                    (role, qualified, "SELECT, " + non_select, role, qualified, "SELECT, INSERT, UPDATE, REFERENCES"),
                ).fetchone() == (False, False)
        for table in CONTRACT_TABLES:
            qualified = f"clientlaunch.{table}"
            assert db.execute(
                "SELECT pg_get_userbyid(c.relowner), NOT EXISTS ("
                "SELECT FROM aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a WHERE a.grantee = 0"
                "), NOT EXISTS ("
                "SELECT FROM pg_attribute col CROSS JOIN LATERAL aclexplode(col.attacl) a "
                "WHERE col.attrelid = c.oid AND a.grantee = 0"
                ") FROM pg_class c WHERE c.oid = %s::regclass",
                (qualified,),
            ).fetchone() == (MIGRATOR, True, True)


def test_disposable_contract_migration_round_trip_and_permissions(contract_migration_base, tmp_path, monkeypatch):
    config, first, _, _ = contract_migration_base
    historical_migration_view(config, tmp_path, monkeypatch,
                              (REVISION, DOCUMENT_REVISION, UPLOAD_REVISION, CONTRACT_REVISION),
                              (*DOCUMENT_TABLES, *CONTRACT_TABLES))
    previous_tables = business_inventory()
    previous_data = existing_contract_data_snapshot()
    previous_acl = existing_contract_acl_snapshot()
    previous_protected = protected_inventory(), protected_grants_snapshot()
    for attempt in range(2):
        config.cmd_opts.x = ["apply=true"]
        command.upgrade(config, CONTRACT_REVISION)
        config.cmd_opts.x = []
        command.current(config, check_heads=True)
        command.check(config)
        assert business_inventory() == sorted([*previous_tables, *((table,) for table in CONTRACT_TABLES)])
        with connect_disposable(MIGRATOR) as db:
            assert db.execute("SELECT version_num FROM clientlaunch.alembic_version").fetchall() == [(CONTRACT_REVISION,)]
            initiation = insert_contract_fixture_row(db, "initiations", **first)
            revision = insert_contract_fixture_row(
                db, "contract_revisions", organization_id=first["organization_id"], initiation_id=initiation,
                revision_no=1, schema_version=1, facts=Jsonb({}), evidence=Jsonb({}), source="extraction",
            )
            insert_contract_fixture_row(
                db, "audit_events", organization_id=first["organization_id"], initiation_id=initiation,
                actor_kind="system", event_type="contract_extracted", object_type="contract_revision",
                object_id=revision, result="success",
            )
        assert_contract_runtime_read_only()
        assert existing_contract_data_snapshot() == previous_data
        assert existing_contract_acl_snapshot() == previous_acl
        assert (protected_inventory(), protected_grants_snapshot()) == previous_protected
        if attempt == 0:
            config.cmd_opts.x = ["apply=true"]
            command.downgrade(config, UPLOAD_REVISION)
            assert business_inventory() == previous_tables
            assert existing_contract_data_snapshot() == previous_data
            assert existing_contract_acl_snapshot() == previous_acl
            assert (protected_inventory(), protected_grants_snapshot()) == previous_protected
            with connect_disposable(MIGRATOR) as db:
                assert db.execute("SELECT version_num FROM clientlaunch.alembic_version").fetchall() == [(UPLOAD_REVISION,)]


def test_disposable_contract_shape_scope_and_claim_constraints(contract_migration_base):
    config, first, second, knowledge_version = contract_migration_base
    command.upgrade(config, CONTRACT_REVISION)
    with connect_disposable(MIGRATOR) as db:
        initiation = insert_contract_fixture_row(db, "initiations", **first)
        second_initiation = insert_contract_fixture_row(db, "initiations", **second)
        sow_kind, thread_id, *defaults = db.execute(
            "SELECT sow_kind, thread_id, workflow_status, stage, pending_action, advance_attempts, repair_rounds, "
            "advance_id, advance_started_at, last_error_code, updated_at = created_at "
            "FROM clientlaunch.initiations WHERE id = %s", (initiation,),
        ).fetchone()
        assert sow_kind == "sow" and isinstance(thread_id, UUID) and thread_id.version == 4
        assert defaults == ["draft", "contract", None, 0, 0, None, None, None, True]
        review = insert_contract_fixture_row(
            db, "initiations", **first, workflow_status="waiting", pending_action="contract_review",
        )
        assert db.execute(
            "SELECT workflow_status, stage, pending_action FROM clientlaunch.initiations WHERE id = %s", (review,),
        ).fetchone() == ("waiting", "contract", "contract_review")
        db.execute("UPDATE clientlaunch.initiations SET workflow_status = 'ready', stage = 'planning', "
                   "pending_action = NULL WHERE id = %s", (review,))
        claim = uuid4()
        started_at = db.execute("SELECT now()").fetchone()[0]
        initiation_cases = (
            ({"client_id": second["client_id"]}, errors.ForeignKeyViolation),
            ({"created_by": second["created_by"]}, errors.ForeignKeyViolation),
            ({"sow_version_id": second["sow_version_id"]}, errors.ForeignKeyViolation),
            ({"sow_version_id": uuid4()}, errors.ForeignKeyViolation),
            ({"sow_version_id": knowledge_version}, errors.ForeignKeyViolation),
            ({"sow_version_id": knowledge_version, "sow_kind": "knowledge"}, errors.CheckViolation),
            ({"thread_id": thread_id}, errors.UniqueViolation),
            ({"requested_start": date(2027, 2, 2), "requested_deadline": date(2027, 2, 1)}, errors.CheckViolation),
            ({"advance_attempts": -1}, errors.CheckViolation),
            ({"repair_rounds": -1}, errors.CheckViolation),
            ({"repair_rounds": 3}, errors.CheckViolation),
            ({"workflow_status": "pending"}, errors.CheckViolation),
            ({"stage": "analysis"}, errors.CheckViolation),
            ({"workflow_status": "waiting", "pending_action": "unknown"}, errors.CheckViolation),
            ({"workflow_status": "waiting"}, errors.CheckViolation),
            ({"pending_action": "contract_review"}, errors.CheckViolation),
            ({"workflow_status": "waiting", "stage": "planning", "pending_action": "contract_review"},
             errors.CheckViolation),
            ({"workflow_status": "running"}, errors.CheckViolation),
            ({"workflow_status": "running", "advance_id": claim}, errors.CheckViolation),
            ({"workflow_status": "running", "advance_started_at": started_at}, errors.CheckViolation),
            ({"advance_id": claim}, errors.CheckViolation),
            ({"advance_started_at": started_at}, errors.CheckViolation),
            ({"advance_id": claim, "advance_started_at": started_at}, errors.CheckViolation),
        )
        for overrides, error in initiation_cases:
            with pytest.raises(error), db.transaction():
                insert_contract_fixture_row(db, "initiations", **(first | overrides))

        contract = {"organization_id": first["organization_id"], "initiation_id": initiation,
                    "revision_no": 1, "schema_version": 1, "facts": Jsonb({}), "evidence": Jsonb({}),
                    "source": "extraction"}
        revision = insert_contract_fixture_row(db, "contract_revisions", **contract)
        for index, source in enumerate(("manager_edit", "clarification"), 2):
            insert_contract_fixture_row(
                db, "contract_revisions",
                **(contract | {"revision_no": index, "source": source, "created_by": first["created_by"]}),
            )
        insert_contract_fixture_row(
            db, "contract_revisions",
            **(contract | {"organization_id": second["organization_id"], "initiation_id": second_initiation}),
        )
        for overrides, error in (
            ({"revision_no": 1}, errors.UniqueViolation),
            ({"revision_no": 0}, errors.CheckViolation),
            ({"schema_version": 0}, errors.CheckViolation),
            ({"initiation_id": second_initiation}, errors.ForeignKeyViolation),
            ({"source": "manager_edit", "created_by": second["created_by"]}, errors.ForeignKeyViolation),
            ({"source": "operator"}, errors.CheckViolation),
            ({"created_by": first["created_by"]}, errors.CheckViolation),
            ({"source": "manager_edit"}, errors.CheckViolation),
            ({"source": "clarification"}, errors.CheckViolation),
            ({"facts": Jsonb([])}, errors.CheckViolation),
            ({"evidence": Jsonb(None)}, errors.CheckViolation),
            ({"facts": None}, errors.NotNullViolation),
        ):
            with pytest.raises(error), db.transaction():
                insert_contract_fixture_row(db, "contract_revisions", **(contract | {"revision_no": 4} | overrides))

        event = {"organization_id": first["organization_id"], "initiation_id": initiation,
                 "actor_kind": "manager", "actor_profile_id": first["created_by"],
                 "event_type": "contract_reviewed", "object_type": "contract_revision", "object_id": revision,
                 "result": "success"}
        recorded = insert_contract_fixture_row(db, "audit_events", **event)
        assert db.execute("SELECT details FROM clientlaunch.audit_events WHERE id = %s", (recorded,)).fetchone() == ({},)
        insert_contract_fixture_row(
            db, "audit_events", organization_id=first["organization_id"],
            actor_kind="system", event_type="system_event", result="success",
        )
        for overrides, error in (
            ({"initiation_id": second_initiation}, errors.ForeignKeyViolation),
            ({"actor_profile_id": second["created_by"]}, errors.ForeignKeyViolation),
            ({"actor_kind": "operator"}, errors.CheckViolation),
            ({"actor_profile_id": None}, errors.CheckViolation),
            ({"actor_kind": "system"}, errors.CheckViolation),
            ({"object_id": None}, errors.CheckViolation),
            ({"object_type": None}, errors.CheckViolation),
            ({"object_type": " \t"}, errors.CheckViolation),
            ({"event_type": " \n"}, errors.CheckViolation),
            ({"result": " "}, errors.CheckViolation),
            ({"details": Jsonb("bad")}, errors.CheckViolation),
        ):
            with pytest.raises(error), db.transaction():
                insert_contract_fixture_row(db, "audit_events", **(event | overrides))

        for statement, target in (
            ("DELETE FROM clientlaunch.initiations WHERE id = %s", initiation),
            ("DELETE FROM clientlaunch.document_versions WHERE id = %s", first["sow_version_id"]),
        ):
            # PostgreSQL 18 reports RESTRICT with a dedicated SQLSTATE.
            with pytest.raises((errors.ForeignKeyViolation, errors.RestrictViolation)), db.transaction():
                db.execute(statement, (target,))


def test_disposable_contract_globals_allow_only_one_running_claim(contract_migration_base):
    config, first, second, _ = contract_migration_base
    command.upgrade(config, CONTRACT_REVISION)
    barrier = Barrier(2)

    def start(scope_values):
        try:
            with connect_disposable(MIGRATOR) as db:
                db.execute("SET LOCAL statement_timeout = '8s'")
                started_at = db.execute("SELECT now()").fetchone()[0]
                barrier.wait(timeout=5)
                insert_contract_fixture_row(
                    db, "initiations", **scope_values, workflow_status="running",
                    advance_id=uuid4(), advance_started_at=started_at,
                )
        except errors.UniqueViolation as error:
            assert error.diag.constraint_name == "uq_initiations_single_running"
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(start, (first, second)))
    assert sorted(results) == [False, True]
    with connect_disposable(MIGRATOR) as db:
        assert db.execute("SELECT count(*) FROM clientlaunch.initiations WHERE workflow_status = 'running'").fetchone() == (1,)
        db.execute("UPDATE clientlaunch.initiations SET workflow_status = 'failed', advance_id = NULL, "
                   "advance_started_at = NULL WHERE workflow_status = 'running'")
        scope_values = second if results[0] else first
        insert_contract_fixture_row(
            db, "initiations", **scope_values, workflow_status="running",
            advance_id=uuid4(), advance_started_at=db.execute("SELECT now()").fetchone()[0],
        )
        assert db.execute("SELECT count(*) FROM clientlaunch.initiations WHERE workflow_status = 'running'").fetchone() == (1,)


@pytest.fixture
def contract_runtime(contract_migration_base):
    config, first, second, knowledge = contract_migration_base
    command.upgrade(config, CONTRACT_REVISION)
    old_acl = existing_contract_acl_snapshot()
    protected = protected_inventory(), protected_grants_snapshot()
    command.upgrade(config, CONTRACT_PERMISSIONS)
    assert existing_contract_acl_snapshot() == old_acl
    assert (protected_inventory(), protected_grants_snapshot()) == protected
    parsed = parse_pdf(synthetic_sows()[0])
    managers = []
    with connect_disposable(MIGRATOR) as db:
        for values in (first, second):
            organization, profile, version = (values[key] for key in ("organization_id", "created_by", "sow_version_id"))
            subject = uuid4()
            db.execute("UPDATE clientlaunch.profiles SET auth_user_id=%s WHERE id=%s", (subject, profile))
            db.execute("UPDATE clientlaunch.clients SET name='Acme Logistics' WHERE id=%s", (values["client_id"],))
            document = db.execute("SELECT document_id FROM clientlaunch.document_versions WHERE id=%s",
                                  (version,)).fetchone()[0]
            db.execute("UPDATE clientlaunch.document_versions SET bucket=%s, object_key=%s, sha256=%s, byte_size=%s, "
                       "page_count=%s WHERE id=%s", (BUCKET, ObjectIdentity(organization, document, version).key,
                                                     parsed.sha256, parsed.byte_length, parsed.page_count, version))
            managers.append(ManagerContext(subject, profile, organization, "Synthetic Manager", "manager", "Synthetic"))
    engine = create_engine(disposable_url(RUNTIME), poolclass=NullPool, hide_parameters=True)
    try:
        yield config, engine, managers, (first, second), knowledge, parsed
    finally:
        engine.dispose()


def create_contract(records, scoped, nonce=None):
    return records.create(nonce or uuid4(), scoped["client_id"], scoped["sow_version_id"])


def contract_outcome(advance, parsed):
    return validate_candidate(advance.source_for(parsed), ExtractionCandidateV1.model_validate(labelled_candidate(1)))


def contract_audit_events(identity):
    with connect_disposable(RUNTIME) as db:
        return db.execute("SELECT event_type, details FROM clientlaunch.audit_events "
                          "WHERE initiation_id=%s ORDER BY created_at,id", (identity,)).fetchall()


def test_disposable_staffed_project_exact_approval_and_concurrent_capacity(review_runtime, confirmed_atlas, monkeypatch):
    from app.db import project_records
    from app.db.knowledge_records import KnowledgeRecords
    from app.db.staffing_records import claim_staffing, edit_staffed, staffed_revision, staffing_status
    from app.document_processing import upload_identity
    from app.knowledge import EMBEDDING_DIMENSIONS, chunk_pdf
    from app.planning import validate_plan
    from app.scheduling import Assignment
    from backend.scripts.synthetic_knowledge import knowledge_pdf
    from backend.scripts.synthetic_sows import atlas_sow
    from backend.tests.test_grounded_planning import sample_candidate

    config, engine, (manager, other), (scoped, _), _, _ = review_runtime
    protected = protected_inventory(), protected_grants_snapshot()
    command.upgrade(config, M4_REVISION)
    with connect_disposable(RUNTIME) as db, pytest.raises(errors.InsufficientPrivilege), db.transaction():
        db.execute("SELECT id FROM clientlaunch.employees FOR UPDATE OF employees")
    command.upgrade(config, M5_REVISION)
    command.downgrade(config, M4_REVISION)
    command.upgrade(config, "head")
    assert (protected_inventory(), protected_grants_snapshot()) == protected
    atlas = parse_pdf(atlas_sow())
    employees, outsider = [], uuid4()
    with connect_disposable(MIGRATOR) as db:
        db.execute("UPDATE clientlaunch.clients SET name='Atlas Logistics' WHERE id=%s", (scoped["client_id"],))
        db.execute("UPDATE clientlaunch.document_versions SET sha256=%s,byte_size=%s,page_count=%s WHERE id=%s",
                   (atlas.sha256, atlas.byte_length, atlas.page_count, scoped["sow_version_id"]))
        for code, skill in enumerate(("data-engineering", "machine-learning", "react"), 1):
            employee, skill_id = uuid4(), uuid4()
            employees.append(employee)
            db.execute("INSERT INTO clientlaunch.employees(id,organization_id,code,display_name,weekly_capacity_minutes) "
                       "VALUES(%s,%s,%s,%s,2400)", (employee, manager.organization_id, f"E-{code}", f"Staff {code}"))
            db.execute("INSERT INTO clientlaunch.skills(id,organization_id,slug,name) VALUES(%s,%s,%s,%s)",
                       (skill_id, manager.organization_id, skill, skill))
            db.execute("INSERT INTO clientlaunch.employee_skills(organization_id,employee_id,skill_id) VALUES(%s,%s,%s)",
                       (manager.organization_id, employee, skill_id))
        db.execute("INSERT INTO clientlaunch.employees(id,organization_id,code,display_name,weekly_capacity_minutes) "
                   "VALUES(%s,%s,'E-foreign','Other organization',2400)", (outsider, other.organization_id))

    database = runtime_db.RuntimeDatabase(Settings(_env_file=None))
    monkeypatch.setattr(database, "session_factory", lambda: runtime_db.create_session_factory(engine))
    knowledge = KnowledgeRecords(database, manager)
    pdf = knowledge_pdf("ai-ml-playbook")
    document = upload_identity(manager, uuid4(), None, "Staffing fixture", pdf, knowledge=True)
    version, _ = knowledge.link(document)
    claim = knowledge.claim_index(document.object.document_id, version.id, version.updated_at, None, recover=False)
    vector = [1.0] + [0.0] * (EMBEDDING_DIMENSIONS - 1)
    published = knowledge.finish_index(claim, 2, [(chunk, vector) for chunk in chunk_pdf(parse_pdf(pdf))], None)
    assert published.is_active
    passages = knowledge.search(vector, 4)
    facts = confirmed_atlas.facts
    candidate = sample_candidate(facts)
    candidate.tasks[-1].skills = ["React"]
    for task in candidate.tasks:
        task.sources = [1]
    draft, report = validate_plan(facts, candidate, passages, 1, 0)
    assignments = [Assignment(task=number, employee_id=employee) for number, employee in enumerate(employees, 1)]

    def seed_confirmed():
        row = create_contract(ContractRecords(engine, manager), scoped)
        revision_id, plan_id = uuid4(), uuid4()
        evidence = confirmed_atlas.evidence.model_copy(update={"sow_version_id": scoped["sow_version_id"]})
        org = manager.organization_id
        with connect_disposable(MIGRATOR) as db:
            db.execute("INSERT INTO clientlaunch.contract_revisions "
                       "(id,organization_id,initiation_id,revision_no,schema_version,facts,evidence,created_by,source) "
                       "VALUES(%s,%s,%s,1,1,%s,%s,%s,'manager_edit')",
                       (revision_id, org, row.id, Jsonb(facts.model_dump(mode="json")), Jsonb(evidence.model_dump(mode="json")),
                        manager.profile_id))
            db.execute("INSERT INTO clientlaunch.audit_events "
                       "(organization_id,initiation_id,actor_kind,actor_profile_id,event_type,result,object_type,object_id,details) "
                       "VALUES(%s,%s,'manager',%s,'contract_confirmed','success','contract_revision',%s,'{}')",
                       (org, row.id, manager.profile_id, revision_id))
            db.execute("INSERT INTO clientlaunch.proposal_revisions "
                       "(id,organization_id,initiation_id,contract_revision_id,revision_no,schema_version,plan,validation_report,"
                       "validation_status,created_by,source) VALUES(%s,%s,%s,%s,1,1,%s,%s,'valid',%s,'initial')",
                       (plan_id, org, row.id, revision_id, Jsonb(draft.model_dump(mode="json")),
                        Jsonb(report.model_dump(mode="json")), manager.profile_id))
            db.execute("UPDATE clientlaunch.initiations SET stage='staffing',workflow_status='ready' WHERE id=%s", (row.id,))
        return row.id, plan_id

    first, base = seed_confirmed()
    second, other_base = seed_confirmed()
    assert staffing_status(engine, manager, first).can_allocate
    with pytest.raises(ContractError, match="initiation_not_found"):
        staffing_status(engine, other, first)
    with pytest.raises(ContractError, match="invalid_staffing_assignment"):
        edit_staffed(engine, manager, first, base, [Assignment(task=1, employee_id=outsider)])
    with claim_staffing(engine, manager, first, expected=base, expected_attempt=0, recovery=None) as initial:
        abandoned = initial.advance_id
    with pytest.raises(ContractError, match="stale_execution_claim"):
        with claim_staffing(engine, manager, first, expected=base, expected_attempt=1, recovery=uuid4()):
            pytest.fail("Wrong staffing recovery reached the runner")
    with claim_staffing(engine, manager, first, expected=base, expected_attempt=1, recovery=abandoned) as recovery:
        recovery.check_active()
        recovery.publish(assignments[:1])
    staffed = staffing_status(engine, manager, first).latest
    assert staffed is not None and staffed.approvable and staffed.plan.schedule.feasible
    assert [(item.task, item.employee_id, item.unassigned_reason) for item in staffed.task_outcomes] == [
        (item.task, item.employee_id, None) for item in assignments
    ]
    replacement = edit_staffed(engine, manager, first, staffed.id, assignments)
    competing = edit_staffed(engine, manager, second, other_base, assignments)
    revised = staffed_revision(engine, manager, first, replacement)
    assert revised.approvable and revised.plan.preceding_revision_id == staffed.id
    with pytest.raises(ContractError, match="proposal_changed"):
        project_records.decide_proposal(engine, manager, first, staffed.id, "approve")

    original = project_records._materialize

    def fail_after_materializing(*args):
        original(*args)
        raise ContractError("execution_interrupted")

    with monkeypatch.context() as transient:
        transient.setattr(project_records, "_materialize", fail_after_materializing)
        with pytest.raises(ContractError, match="execution_interrupted"):
            project_records.decide_proposal(engine, manager, first, replacement, "approve")
    with connect_disposable(RUNTIME) as db:
        assert db.execute("SELECT (SELECT count(*) FROM clientlaunch.projects), (SELECT count(*) FROM clientlaunch.approvals), "
                          "(SELECT count(*) FROM clientlaunch.capacity_reservations)").fetchone() == (0, 0, 0)
        assert db.execute("SELECT id FROM clientlaunch.employees WHERE id=%s FOR UPDATE OF employees",
                          (employees[0],)).fetchone() == (employees[0],)
        assert db.execute("SELECT column_name FROM information_schema.column_privileges "
                          "WHERE grantee=current_user AND table_schema='clientlaunch' "
                          "AND table_name='employees' AND privilege_type='UPDATE'").fetchall() == [("capacity_lock_guard",)]
        for value, expected_error in ((False, errors.CheckViolation), (None, errors.NotNullViolation)):
            with pytest.raises(expected_error), db.transaction():
                db.execute("UPDATE clientlaunch.employees SET capacity_lock_guard=%s WHERE id=%s", (value, employees[0]))
        for statement in (
            "DELETE FROM clientlaunch.capacity_reservations", "UPDATE clientlaunch.projects SET name='changed'",
            "UPDATE clientlaunch.employees SET display_name='changed'", "UPDATE clientlaunch.approvals SET decision='reject'",
            "UPDATE clientlaunch.employees SET weekly_capacity_minutes=1",
        ):
            with pytest.raises(errors.InsufficientPrivilege), db.transaction():
                db.execute(statement)

    barrier = Barrier(2)

    def approve(subject, target):
        barrier.wait(timeout=10)
        try:
            return project_records.decide_proposal(engine, manager, subject, target, "approve")
        except ContractError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(approve, first, replacement), pool.submit(approve, second, competing)]
        results = [future.result(timeout=20) for future in futures]
    assert results.count("capacity_conflict") == 1
    winner = next(result for result in results if result != "capacity_conflict")
    selected = first if winner.proposal_revision_id == replacement else second
    losing_run, stale = (second, competing) if selected == first else (first, replacement)
    assert staffed_revision(engine, manager, losing_run, stale).needs_reschedule
    with pytest.raises(ContractError, match="capacity_conflict"):
        project_records.decide_proposal(engine, manager, losing_run, stale, "approve")
    project = project_records.project_detail(engine, manager, winner.project_id)
    assert project.initiation_id == selected and len(project.tasks) == 3
    assert sum(day.minutes for task in project.tasks for day in task.reservations) == 1440
    assert project_records.decide_proposal(engine, manager, selected, winner.proposal_revision_id, "approve") == winner
    with pytest.raises(ContractError, match="project_not_found"):
        project_records.project_detail(engine, other, winner.project_id)
    with connect_disposable(RUNTIME) as db:
        assert db.execute("SELECT count(*) FROM clientlaunch.projects").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM clientlaunch.audit_events WHERE event_type='project_created'").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM clientlaunch.audit_events "
                          "WHERE event_type='project_capacity_conflict' AND object_id=%s", (stale,)).fetchone() == (1,)

    with connect_disposable(MIGRATOR) as db:
        db.execute("INSERT INTO clientlaunch.contract_revisions "
                   "(organization_id,initiation_id,revision_no,schema_version,facts,evidence,created_by,source) "
                   "SELECT organization_id,initiation_id,revision_no + 1,schema_version,facts,evidence,created_by,source "
                   "FROM clientlaunch.contract_revisions WHERE initiation_id=%s", (losing_run,))
    older = staffed_revision(engine, manager, losing_run, stale)
    assert not older.approvable and older.needs_reschedule
    assert stale in {item.id for item in staffing_status(engine, manager, losing_run).history}

    async def verify(_settings, token):
        identities = {"fixture-manager": manager.auth_user_id, "fixture-other": other.auth_user_id}
        if token not in identities:
            raise InvalidAccessToken()
        return AuthenticatedIdentity(identities[token])

    monkeypatch.setattr(authentication, "verify_access_token", verify)
    monkeypatch.setattr(runtime_db, "create_runtime_engine", lambda _settings: engine)
    authorized = {"Authorization": "Bearer fixture-manager"}
    with TestClient(create_app(Settings(_env_file=None))) as http:
        path = f"/api/v1/projects/{project.id}"
        assert http.get(path).status_code == 401
        assert http.get(path, headers={"Authorization": "Bearer fixture-other"}).status_code == 404
        response = http.get(path, headers=authorized)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert response.json() == project.model_dump(mode="json")
        replayed = http.post(f"/api/v1/initiations/{selected}/decision", headers=authorized, json={
            "expected_revision_id": str(winner.proposal_revision_id), "decision": "approve",
        })
        assert replayed.status_code == 200 and replayed.json()["project_id"] == str(project.id)

    _verify_committed_project_communication(engine, manager, other, project, monkeypatch)


def _verify_committed_project_communication(engine, manager, other, project, monkeypatch):
    from datetime import timedelta
    from unittest.mock import Mock

    import httpx
    from langchain_core.messages import AIMessage

    from app.api import communication
    from app.communication import Presentation
    from app.db import email_delivery
    from app.db.clarification_records import clarification_status
    from app.db.communication_records import communication_status, get_report_source, save_draft
    from app.db.email_delivery import Reconciliation, decide_email, reconcile_email, send_email
    from app.integrations.brevo import BrevoResult, dispatch_transactional_email

    identity = project.initiation_id
    with connect_disposable(MIGRATOR) as db:
        db.execute("UPDATE clientlaunch.clients SET contact_name='Synthetic Contact',contact_email='demo@example.test',"
                   "contact_verified_at=now() WHERE id=(SELECT client_id FROM clientlaunch.initiations WHERE id=%s)",
                   (identity,))
    settings = Settings(
        _env_file=None, generation_provider="gemini", communication_model="gemini-fixture",
        gemini_api_key="synthetic-model-key",
        brevo_email_enabled=True, brevo_api_key="synthetic-brevo-key", brevo_sender_name="Synthetic Sender",
        brevo_sender_email="sends@example.test", brevo_test_recipient="demo@example.test",
    )
    exact, contract = get_report_source(engine, manager, project.id)
    assert exact == project
    assert not clarification_status(engine, manager, identity).can_record
    with pytest.raises(ContractError, match="project_not_found"):
        get_report_source(engine, other, project.id)
    model = Mock()
    model.bind.return_value.invoke.return_value = AIMessage(
        content='{"tone":"formal","detail":"detailed","first":"assignments"}',
        response_metadata={"finish_reason": "STOP"},
    )
    monkeypatch.setattr(communication, "create_gemini_model", lambda *_args, **_kwargs: model)
    headers = {"Authorization": "Bearer fixture-manager"}
    base = f"/api/v1/initiations/{identity}/communication"
    with TestClient(create_app(settings)) as http:
        report_url = f"/api/v1/projects/{project.id}/onboarding-report"
        for route in (report_url, base):
            assert http.get(route, headers={"Authorization": "Bearer fixture-other"}).status_code == 404
        report = http.post(report_url, headers=headers, json={"expected_revision_id": str(contract.id)})
        assert report.status_code == 200
        assert report.json()["project"] == exact.model_dump(mode="json")
        assert report.json()["sections"][0] == "assignments"
        draft_route = f"{base}/drafts"
        generated = http.post(draft_route, headers=headers, json={
            "expected_revision_id": str(contract.id), "purpose": "project_confirmation",
        })
        assert generated.status_code == 200, generated.json()
        old = UUID(generated.json()["id"])
        assert "Synthetic Contact" in generated.json()["body"]
        assert all(task.employee_name in generated.json()["body"] for task in exact.tasks)
        assert http.post(f"{draft_route}/{old}/send", headers=headers, json={"confirm": True}).status_code == 409
        for invalid_confirmation in (False, 1, 1.0):
            assert http.post(f"{draft_route}/{old}/decision", headers=headers, json={
                "decision": "approve", "confirm": invalid_confirmation,
            }).status_code == 422
        approved = http.post(f"{draft_route}/{old}/decision", headers=headers, json={"decision": "approve", "confirm": True})
        assert approved.status_code == 200 and approved.json()["delivery"]["status"] == "pending"
        prior_delivery = approved.json()["delivery"]

    blocked = settings.model_copy(update={"brevo_email_enabled": False})
    transport_entered, release = Event(), Event()
    attempts = []

    def provider(request):
        import json

        payload = json.loads(request.content)
        assert payload["to"] == [{"email": "demo@example.test"}]
        attempts.append(payload)
        transport_entered.set()
        assert release.wait(10)
        raise httpx.ReadTimeout("Simulated response loss", request=request)

    monkeypatch.setattr(email_delivery, "dispatch_transactional_email", lambda prepared: dispatch_transactional_email(
        prepared, transport=httpx.MockTransport(provider),
    ))
    with pytest.raises(ContractError, match="email_configuration"):
        send_email(engine, blocked, manager, identity, old)
    assert not attempts
    snapshot = communication_status(engine, manager, identity, offset=0, can_generate=True)
    assert snapshot.deliveries[0].status == "pending"
    new = save_draft(engine, manager, identity, contract.id, "project_confirmation", None, old, Presentation())
    with pytest.raises(ContractError, match="email_draft_changed"):
        send_email(engine, settings, manager, identity, old)
    mismatched = settings.model_copy(update={"brevo_test_recipient": "unapproved@example.test"})
    with pytest.raises(ContractError, match="email_recipient_blocked"):
        decide_email(engine, mismatched, manager, identity, new.id, "approve")
    same = decide_email(engine, settings, manager, identity, new.id, "approve")
    assert str(same.delivery.id) == prior_delivery["id"] and same.delivery.draft_id == new.id
    with pytest.raises(ContractError, match="initiation_not_found"):
        send_email(engine, settings, other, identity, new.id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(send_email, engine, settings, manager, identity, new.id)
        try:
            assert transport_entered.wait(10)
            concurrent = pool.submit(send_email, engine, settings, manager, identity, new.id).result(timeout=10)
            assert concurrent.status == "dispatching"
        finally:
            release.set()
        failed = first.result(timeout=10)
    assert failed.status == "uncertain" and failed.provider_message_id is None
    assert send_email(engine, settings, manager, identity, new.id) == failed and len(attempts) == 1
    with connect_disposable(RUNTIME) as db, pytest.raises(errors.CheckViolation), db.transaction():
        db.execute("UPDATE clientlaunch.email_deliveries SET status='pending', dispatch_token=NULL, "
                   "dispatch_claimed_at=NULL WHERE id=%s", (failed.id,))
    history = communication_status(engine, manager, identity, offset=0, can_generate=False).delivery_events
    assert {event.draft_id for event in history if event.event == "email_dispatch_blocked"} == {old}
    assert {event.draft_id for event in history if event.event == "email_provider_outcome"} == {new.id}
    with pytest.raises(ContractError, match="email_already_claimed"):
        save_draft(engine, manager, identity, contract.id, "project_confirmation", None, new.id, Presentation())
    with pytest.raises(ContractError, match="email_reconciliation_invalid"):
        reconcile_email(engine, manager, identity, new.id, Reconciliation(
            delivery_id=failed.id, expected_status="uncertain", outcome="delivered", evidence="recipient_confirmation", confirm=True,
        ))
    delivered = reconcile_email(engine, manager, identity, new.id, Reconciliation(
        delivery_id=failed.id, expected_status="uncertain", outcome="delivered", evidence="provider_activity",
        provider_message_id="<confirmed@example.test>", confirm=True,
    ))
    assert delivered.status == "delivered" and delivered.accepted_at <= delivered.delivered_at
    assert send_email(engine, settings, manager, identity, new.id) == delivered and len(attempts) == 1

    kickoff = save_draft(engine, manager, identity, contract.id, "kickoff", None, None, Presentation())
    assert decide_email(engine, settings, manager, identity, kickoff.id, "skip").delivery is None
    with pytest.raises(ContractError, match="email_not_approved"):
        send_email(engine, settings, manager, identity, kickoff.id)
    kickoff = save_draft(engine, manager, identity, contract.id, "kickoff", None, kickoff.id, Presentation(tone="formal"))
    decide_email(engine, settings, manager, identity, kickoff.id, "approve")
    claimed, token, _ = email_delivery._claim(engine, settings, manager, identity, kickoff.id)
    assert claimed.status == "dispatching"
    reconcile = Reconciliation(
        delivery_id=claimed.id, expected_status="dispatching", outcome="uncertain", evidence="execution_stopped", confirm=True,
    )
    with pytest.raises(ContractError, match="email_reconciliation_invalid"):
        reconcile_email(engine, manager, identity, kickoff.id, reconcile)
    with monkeypatch.context() as bounded:
        bounded.setattr(email_delivery, "DISPATCH_RECONCILIATION_GRACE", timedelta())
        reconciled = reconcile_email(engine, manager, identity, kickoff.id, reconcile)
    assert reconciled.status == "uncertain"
    result = BrevoResult("accepted", 201, 0.1, "fake acceptance", "<late@example.test>")
    with pytest.raises(ContractError, match="email_delivery_changed"):
        email_delivery._finish(engine, manager, identity, kickoff.id, uuid4(), result)
    accepted = email_delivery._finish(engine, manager, identity, kickoff.id, token, result)
    assert accepted.status == "provider_accepted" and accepted.delivered_at is None
    assert send_email(engine, settings, manager, identity, kickoff.id) == accepted and len(attempts) == 1

    with connect_disposable(RUNTIME) as db:
        assert db.execute("SELECT has_function_privilege(current_user, "
                          "'clientlaunch.guard_email_delivery_history()', 'EXECUTE')").fetchone() == (False,)
        with pytest.raises(errors.CheckViolation), db.transaction():
            db.execute("UPDATE clientlaunch.email_deliveries SET provider_message_id='<rewrite@example.test>' "
                       "WHERE id=%s", (accepted.id,))
        with pytest.raises(errors.ForeignKeyViolation), db.transaction():
            db.execute("INSERT INTO clientlaunch.email_drafts (organization_id, initiation_id, contract_revision_id, "
                       "project_id, created_by, purpose, slot_key, revision_no, recipient, subject, body, selection) "
                       "SELECT organization_id, initiation_id, id, %s, %s, 'kickoff', 'kickoff', 1, "
                       "'demo@example.test', 'Fixture', 'Fixture', '{}' FROM clientlaunch.contract_revisions "
                       "WHERE organization_id=%s AND initiation_id<>%s LIMIT 1",
                       (project.id, manager.profile_id, manager.organization_id, identity))
        events = db.execute("SELECT event_type, actor_kind, details FROM clientlaunch.audit_events WHERE initiation_id=%s "
                            "AND left(event_type,6)='email_' ORDER BY created_at", (identity,)).fetchall()
        assert sum(event == "email_dispatch_claimed" for event, _, _ in events) == 2
        assert ("email_dispatch_blocked", "manager") in {(event, actor) for event, actor, _ in events}
        assert all(actor == "system" for event, actor, _ in events if event == "email_provider_outcome")
        assert all("demo@example.test" not in str(details) and "Synthetic Contact" not in str(details) for _, _, details in events)
        for statement in ("UPDATE clientlaunch.email_drafts SET body='altered'",
                          "UPDATE clientlaunch.approvals SET decision='skip'",
                          "DELETE FROM clientlaunch.email_deliveries"):
            with pytest.raises(errors.InsufficientPrivilege), db.transaction():
                db.execute(statement)


@pytest.fixture
def review_runtime(contract_runtime):
    config = contract_runtime[0]
    command.upgrade(config, REVIEW_PERMISSIONS)
    return contract_runtime


def start_reviewable(engine, manager, values, parsed, candidate=None):
    row = create_contract(ContractRecords(engine, manager), values)
    with extraction_advance(engine, manager, row.id) as advance:
        outcome = validate_candidate(advance.source_for(parsed), ExtractionCandidateV1.model_validate(
            labelled_candidate(1) if candidate is None else candidate,
        ))
        return row, advance.complete(parsed, outcome)



def test_disposable_m6_clarification_provenance_and_resumption(review_runtime, confirmed_atlas, monkeypatch):
    from app.db.clarification_records import clarification_status
    from app.db.planning_records import planning_status
    from backend.tests.test_communication import atlas_missing_commencement

    config, engine, (manager, other), (values, _), _, _ = review_runtime
    protected = protected_inventory(), protected_grants_snapshot()
    command.upgrade(config, M6_REVISION)
    command.downgrade(config, M5_REVISION)
    command.upgrade(config, M6_REVISION)
    assert (protected_inventory(), protected_grants_snapshot()) == protected
    row = create_contract(ContractRecords(engine, manager), values)

    base_id, draft_id = uuid4(), uuid4()
    snapshot = atlas_missing_commencement(confirmed_atlas)
    evidence = snapshot.evidence.model_copy(update={"sow_version_id": row.sow_version_id})

    with connect_disposable(MIGRATOR) as db:
        db.execute("INSERT INTO clientlaunch.contract_revisions "
                   "(id,organization_id,initiation_id,revision_no,schema_version,facts,evidence,created_by,source) "
                   "VALUES(%s,%s,%s,1,1,%s,%s,%s,'manager_edit')",
                   (base_id, row.organization_id, row.id, Jsonb(snapshot.facts.model_dump(mode="json")),
                    Jsonb(evidence.model_dump(mode="json")), manager.profile_id))
        db.execute("UPDATE clientlaunch.initiations SET stage='clarification',workflow_status='waiting',"
                   "pending_action='clarification' WHERE id=%s", (row.id,))
        db.execute("INSERT INTO clientlaunch.proposal_revisions "
                   "(id,organization_id,initiation_id,contract_revision_id,revision_no,schema_version,plan,validation_report,"
                   "validation_status,created_by,source) VALUES(%s,%s,%s,%s,1,1,'{}','{}','valid',%s,'initial')",
                   (draft_id, row.organization_id, row.id, base_id, manager.profile_id))
        db.execute("INSERT INTO clientlaunch.audit_events "
                   "(organization_id,initiation_id,actor_kind,actor_profile_id,event_type,result,object_type,object_id,details) "
                   "VALUES(%s,%s,'manager',%s,'contract_confirmed','success','contract_revision',%s,'{}')",
                   (row.organization_id, row.id, manager.profile_id, base_id))

    async def verify(_settings, token):
        identities = {"fixture-manager": manager.auth_user_id, "fixture-other": other.auth_user_id}
        if token not in identities:
            raise InvalidAccessToken()
        return AuthenticatedIdentity(identities[token])

    monkeypatch.setattr(authentication, "verify_access_token", verify)
    monkeypatch.setattr(runtime_db, "create_runtime_engine", lambda _settings: engine)
    headers = {"Authorization": "Bearer fixture-manager"}
    foreign = {"Authorization": "Bearer fixture-other"}
    root = f"/api/v1/initiations/{row.id}/clarifications"
    with TestClient(create_app(Settings(_env_file=None))) as http:
        assert http.get(root, headers=foreign).status_code == 404
        status = http.get(root, headers=headers).json()
        active = next(item for item in status["questions"] if "commencement" in item["resolutions"])
        question_cmd = {"expected_revision_id": str(base_id), "question_key": active["key"]}
        saved = http.post(f"{root}/questions", headers=headers, json=question_cmd)
        assert saved.status_code == 200
        question_id = UUID(saved.json()["id"])
        assert http.post(f"{root}/questions", headers=headers, json=question_cmd).json()["id"] == str(question_id)
        reply_cmd = {"expected_revision_id": str(base_id), "reply": {
            "source": "recorded_client_reply", "response": "We confirm 2027-04-05 as commencement.",
            "resolution": "commencement", "value": "2027-04-05", "confirm": True,
        }}
        path = f"{root}/{question_id}/reply"
        keyed = headers | {"Idempotency-Key": str(uuid4())}
        assert http.post(path, headers=foreign | {"Idempotency-Key": str(uuid4())}, json=reply_cmd).status_code == 404
        assert http.post(path, headers=headers, json=reply_cmd).status_code == 400
        recorded = http.post(path, headers=keyed, json=reply_cmd)
        assert recorded.status_code == 200, recorded.json()
        current_id = UUID(recorded.json()["answer_revision_id"])
        assert recorded.json()["response_source"] == "recorded_client_reply"
        assert http.post(path, headers=keyed, json=reply_cmd).json()["answer_revision_id"] == str(current_id)
        assert http.post(path, headers=headers | {"Idempotency-Key": str(uuid4())}, json=reply_cmd).status_code == 409
        different = reply_cmd | {"reply": reply_cmd["reply"] | {"response": "2027-04-05 is confirmed."}}
        assert http.post(path, headers=keyed, json=different).json()["detail"]["code"] == "idempotency_conflict"
        state = planning_status(engine, manager, row.id)
        assert state.available and state.plan is None and state.contract_revision_id == current_id
        exact = ContractRecords(engine, manager).get_revision(row.id, current_id)
        assert exact.evidence.spans[-1].clarification_id == question_id
        assert exact.evidence.spans[-1].recorded_by == manager.profile_id

        correction = {"expected_revision_id": str(current_id), "correct": True,
                      "reply": {"source": "manager_input", "response": "The date is still pending.", "confirm": True}}
        corrected = http.post(path, headers=headers | {"Idempotency-Key": str(uuid4())}, json=correction)
        assert corrected.status_code == 200
        assert corrected.json()["supersedes_id"] == str(question_id)
        latest = clarification_status(engine, manager, row.id)
        assert latest.stage == "clarification" and latest.questions
        assert not planning_status(engine, manager, row.id).available
        assert {item.response_source for item in latest.history if item.state == "answered"} == {
            "manager_input", "recorded_client_reply",
        }

    with pytest.raises(CommandError, match="SQLSTATE 23514"):
        command.downgrade(config, M5_REVISION)
    with connect_disposable(RUNTIME) as db:
        with pytest.raises(errors.CheckViolation), db.transaction():
            db.execute("UPDATE clientlaunch.clarifications SET response='Rewritten reply' WHERE id=%s", (question_id,))
        with pytest.raises(errors.ForeignKeyViolation), db.transaction():
            db.execute("INSERT INTO clientlaunch.email_drafts (organization_id, initiation_id, contract_revision_id, "
                       "clarification_id, created_by, purpose, slot_key, revision_no, recipient, subject, body, selection) "
                       "VALUES (%s, %s, %s, %s, %s, 'clarification', %s, 1, 'demo@example.test', 'Fixture', 'Fixture', '{}')",
                       (row.organization_id, row.id, current_id, question_id, manager.profile_id, f"clarification:{question_id}"))
        assert db.execute("SELECT contract_revision_id FROM clientlaunch.proposal_revisions WHERE id=%s", (draft_id,)).fetchone() == (base_id,)
        assert db.execute("SELECT count(*) FROM clientlaunch.contract_revisions WHERE initiation_id=%s", (row.id,)).fetchone() == (3,)
        events = db.execute("SELECT actor_profile_id, details, object_id FROM clientlaunch.audit_events "
                            "WHERE initiation_id=%s AND event_type='clarification_reply_recorded'", (row.id,)).fetchall()
        assert len(events) == 2 and all(actor == manager.profile_id for actor, _, _ in events)
        assert all("response" not in details and "2027-04-05" not in str(details) for _, details, _ in events)
        assert {details["response_source"] for _, details, _ in events} == {"manager_input", "recorded_client_reply"}
        for statement in ("UPDATE clientlaunch.contract_revisions SET facts='{}'",
                          "UPDATE clientlaunch.clarifications SET question='{}'",
                          "DELETE FROM clientlaunch.clarifications", "DELETE FROM clientlaunch.audit_events"):
            with pytest.raises(errors.InsufficientPrivilege), db.transaction():
                db.execute(statement)


def test_disposable_m6_retains_email_history_on_rejected_downgrade(review_runtime):
    config, engine, (manager, _), (values, _), _, parsed = review_runtime
    command.upgrade(config, M6_REVISION)
    row, revision = start_reviewable(engine, manager, values, parsed)
    scope = {"organization_id": row.organization_id, "initiation_id": row.id}
    with connect_disposable(MIGRATOR) as db:
        proposal = insert_contract_fixture_row(
            db, "proposal_revisions", **scope, contract_revision_id=revision.id, revision_no=1, schema_version=1,
            plan=Jsonb({}), validation_report=Jsonb({}), validation_status="valid", created_by=manager.profile_id,
            source="initial",
        )
        approval = insert_contract_fixture_row(
            db, "approvals", **scope, proposal_revision_id=proposal, actor_id=manager.profile_id, decision="approve",
        )
        project = insert_contract_fixture_row(
            db, "projects", **scope, client_id=row.client_id, proposal_revision_id=proposal, approval_id=approval,
            name="Synthetic kickoff", start_date=date(2027, 4, 5), deadline=date(2027, 5, 14),
        )
        draft = insert_contract_fixture_row(
            db, "email_drafts", **scope, contract_revision_id=revision.id, project_id=project,
            created_by=manager.profile_id, purpose="kickoff", slot_key="kickoff", revision_no=1,
            recipient="fixture@example.test", subject="Synthetic kickoff", body="Synthetic content", selection=Jsonb({}),
        )
        assert db.execute("SELECT count(*) FROM clientlaunch.clarifications").fetchone() == (0,)

    with pytest.raises(CommandError, match="SQLSTATE 23514"):
        command.downgrade(config, M5_REVISION)
    with connect_disposable(RUNTIME) as db:
        assert db.execute("SELECT id FROM clientlaunch.email_drafts").fetchall() == [(draft,)]


def test_disposable_m4_scoped_index_publication_and_exact_confirmed_plan(review_runtime, monkeypatch):
    from app.contract_analysis.review import Correction
    from app.db.document_records import DocumentError
    from app.db.knowledge_records import KnowledgeRecords
    from app.db.planning_records import planning_advance, planning_status
    from app.document_processing import upload_identity
    from app.knowledge import EMBEDDING_DIMENSIONS, chunk_pdf, validate_vector
    from app.planning import validate_plan
    from backend.scripts.synthetic_knowledge import knowledge_pdf
    from backend.scripts import verify_m4
    from backend.tests.test_grounded_planning import sample_candidate

    config, engine, (manager, other), (first, _), _, parsed = review_runtime
    protected = protected_inventory(), protected_grants_snapshot()
    command.upgrade(config, M4_REVISION)
    command.downgrade(config, REVIEW_PERMISSIONS)
    command.upgrade(config, M4_REVISION)
    assert (protected_inventory(), protected_grants_snapshot()) == protected
    with connect_disposable(RUNTIME) as db:
        for statement in (
            "UPDATE clientlaunch.document_chunks SET section = 'unauthorized'",
            "DELETE FROM clientlaunch.proposal_revisions",
            "UPDATE clientlaunch.proposal_revisions SET plan = '{}'::jsonb",
        ):
            with pytest.raises(errors.InsufficientPrivilege), db.transaction():
                db.execute(statement)

    pdf = knowledge_pdf("ai-ml-playbook")
    historical = upload_identity(manager, uuid4(), None, "Historical playbook", pdf, knowledge=True)
    legacy_vector = "[1," + ",".join(["0"] * (verify_m4.EMBEDDING_DIMENSIONS - 1)) + "]"
    local_vector = "[1," + ",".join(["0"] * (EMBEDDING_DIMENSIONS - 1)) + "]"
    with connect_disposable(MIGRATOR) as db:
        historical_document = insert_contract_fixture_row(
            db, "documents", id=historical.object.document_id, organization_id=manager.organization_id,
            kind="knowledge", title=historical.title, created_by=manager.profile_id,
        )
        historical_version = insert_contract_fixture_row(
            db, "document_versions", id=historical.object.version_id, organization_id=manager.organization_id,
            document_id=historical_document, kind="knowledge", version_no=1, bucket=BUCKET,
            object_key=historical.object.key, sha256=historical.sha256, byte_size=historical.byte_size,
            status="indexed", page_count=2, is_active=True, embedding_model=verify_m4.EMBEDDING_MODEL,
            embedding_dimensions=verify_m4.EMBEDDING_DIMENSIONS, embedding_format=verify_m4.EMBEDDING_FORMAT,
        )
        historical_chunk = db.execute("""
            INSERT INTO clientlaunch.document_chunks
            (organization_id,document_version_id,ordinal,page_start,page_end,section,chunk_text,embedding)
            VALUES (%s,%s,1,1,1,'Historical fixture','Synthetic history',%s::extensions.vector(768)) RETURNING id
        """, (manager.organization_id, historical_version, legacy_vector)).fetchone()[0]
    command.upgrade(config, BGE_REVISION)
    command.downgrade(config, M6_REVISION)
    command.upgrade(config, BGE_REVISION)
    database = runtime_db.RuntimeDatabase(Settings(_env_file=None))
    monkeypatch.setattr(database, "session_factory", lambda: runtime_db.create_session_factory(engine))
    own = KnowledgeRecords(database, manager)
    foreign = KnowledgeRecords(database, other)
    assert own.passage(historical_chunk).version_id == historical_version
    assert not own.has_index()
    with connect_disposable(RUNTIME) as db, pytest.raises(errors.CheckViolation), db.transaction():
        db.execute("""
            INSERT INTO clientlaunch.document_chunks
            (organization_id,document_version_id,ordinal,page_start,page_end,chunk_text,embedding_bge)
            VALUES (%s,%s,99,1,1,'Wrong profile',%s::extensions.vector(384))
        """, (manager.organization_id, historical_version, local_vector))
    upload = upload_identity(manager, uuid4(), None, "Synthetic playbook", pdf, knowledge=True)
    version, created = own.link(upload)
    assert created and own.link(upload)[0].id == version.id
    document_id = upload.object.document_id
    vectors = validate_vector([1.0] + [0.0] * (EMBEDDING_DIMENSIONS - 1))
    knowledge_pdf_parsed = parse_pdf(pdf)
    embedded = [(chunk, vectors) for chunk in chunk_pdf(knowledge_pdf_parsed)]
    claim = own.claim_index(document_id, version.id, version.updated_at, None, recover=False)
    published = own.finish_index(claim, 2, embedded, None)
    assert published.is_active and own.claim_index(document_id, version.id, version.updated_at, None, recover=False).id == version.id
    assert own.has_index() and not foreign.has_index()
    with connect_disposable(RUNTIME) as db, pytest.raises(errors.CheckViolation), db.transaction():
        db.execute("""
            INSERT INTO clientlaunch.document_chunks
            (organization_id,document_version_id,ordinal,page_start,page_end,chunk_text,embedding)
            VALUES (%s,%s,99,1,1,'Wrong profile',%s::extensions.vector(768))
        """, (manager.organization_id, version.id, legacy_vector))
    hits = own.search(vectors, 4)
    assert len(hits) == 2 and {hit.page_start for hit in hits} == {1, 2}
    assert foreign.search(vectors, 4) == []
    with pytest.raises(DocumentError, match="knowledge_source_not_found"):
        foreign.passage(hits[0].chunk_id)
    new_upload = upload_identity(manager, uuid4(), document_id, None, pdf, knowledge=True)
    version_two, _ = own.link(new_upload)
    newer = own.claim_index(document_id, version_two.id, version_two.updated_at, version.id, recover=False)
    assert own.finish_index(newer, None, [], "invalid_embedding").status == "failed"
    assert {hit.version_id for hit in own.search(vectors, 4)} == {version.id}
    with pytest.raises(DocumentError, match="processing_claim_lost"):
        own.finish_index(newer, 2, embedded, None)
    _, versions, _, _ = own.knowledge_detail(document_id, 20, 0)
    retry = own.claim_index(document_id, version_two.id, versions[0].updated_at, version.id, recover=False)
    own.finish_index(retry, 2, embedded, None)
    with pytest.raises(CommandError, match="SQLSTATE P0001"):
        command.downgrade(config, M6_REVISION)
    assert {hit.version_id for hit in own.search(vectors, 4)} == {version_two.id}
    assert own.passage(hits[0].chunk_id).version_id == version.id
    assert own.passage(historical_chunk).document_id == historical_document

    row, snapshot = start_reviewable(engine, manager, first, parsed)
    with pytest.raises(ContractError, match="planning_not_ready"):
        with planning_advance(engine, manager, row.id, snapshot.id, 0, None):
            pytest.fail("Unconfirmed contract reached the planner")
    edit = Correction.model_validate({"manager_dates": {"commencement": "2027-01-04"}})
    revised = execute_review(engine, manager, row.id, ReviewCommand(snapshot.id, uuid4(), edit),
                             lambda _: parsed, lambda: None)
    result = execute_review(engine, manager, row.id, ReviewCommand(revised.revision_id, uuid4(), None),
                            lambda _: parsed, lambda: None)
    assert result.stage == "planning"
    with pytest.raises(ContractError, match="revision_changed"):
        with planning_advance(engine, manager, row.id, snapshot.id, 0, None):
            pytest.fail("A superseded contract reached the planner")
    with pytest.raises(ContractError, match="initiation_not_found"):
        planning_status(engine, other, row.id)
    with planning_advance(engine, manager, row.id, revised.revision_id, 0, None) as advance:
        assert advance is not None
        assert planning_status(engine, manager, row.id).workflow_status == "running"
        claim_id = advance.advance_id
    with pytest.raises(ContractError, match="stale_execution_claim"):
        with planning_advance(engine, manager, row.id, revised.revision_id, 1, uuid4()):
            pytest.fail("Wrong recovery handle reached the planner")
    with planning_advance(engine, manager, row.id, revised.revision_id, 1, claim_id) as advance:
        assert advance is not None
        facts = advance.source.facts
        draft_response = sample_candidate(facts)
        for task in draft_response.tasks:
            task.sources = [1]
            if not task.requirements:
                task.requirements = [next(item.id for item in facts.facts if item.state == "stated")]
        plan, validation = validate_plan(facts, draft_response, own.search(vectors, 4), 1, 0)
        advance.publish(plan, validation)
    status = planning_status(engine, manager, row.id)
    assert status.stage == "staffing" and status.attempts == 2
    assert status.plan is not None and status.plan.contract_revision_id == revised.revision_id
    assert status.plan.draft == plan
    with planning_advance(engine, manager, row.id, revised.revision_id, 2, None) as replay:
        assert replay is None

    changed, initial = start_reviewable(engine, manager, first, parsed)
    reviewed = execute_review(engine, manager, changed.id, ReviewCommand(initial.id, uuid4(), edit),
                              lambda _: parsed, lambda: None)
    execute_review(engine, manager, changed.id, ReviewCommand(reviewed.revision_id, uuid4(), None),
                   lambda _: parsed, lambda: None)
    with planning_advance(engine, manager, changed.id, reviewed.revision_id, 0, None) as advance:
        # Simulate an out-of-band superseding revision while model work is in flight.
        with connect_disposable(MIGRATOR) as db:
            db.execute(
                "INSERT INTO clientlaunch.contract_revisions "
                "(organization_id, initiation_id, revision_no, schema_version, facts, evidence, created_by, source) "
                "SELECT organization_id, initiation_id, revision_no + 1, schema_version, facts, evidence, "
                "created_by, source FROM clientlaunch.contract_revisions WHERE id = %s",
                (reviewed.revision_id,),
            )
        with pytest.raises(ContractError, match="revision_changed"):
            advance.publish(plan, validation)
    assert planning_status(engine, manager, changed.id).plan is None


def test_disposable_bge_reindex_and_retrieval_resume(review_runtime, monkeypatch, tmp_path):
    from app.api import knowledge
    from app.db.knowledge_records import INDEX_CLAIM_TIMEOUT, PROFILE
    from app.knowledge import chunk_pdf
    from backend.scripts import integration_knowledge as runner, verify_m4 as m4
    from backend.scripts.synthetic_knowledge import CORPUS, RETRIEVAL_CASES, knowledge_pdf

    settings = Settings(_env_file=None, langsmith_tracing=False)
    if not (settings.bge_model_dir / "model.onnx").is_file():
        pytest.skip("Provision the pinned BGE files to run the real-inference integration test.")
    config, engine, (manager, _), (first, _), _, _ = review_runtime
    command.upgrade(config, BGE_REVISION)
    initiation = create_contract(ContractRecords(engine, manager), first)
    atlas = {"initiation_id": str(initiation.id)}
    sources, objects = {}, {}
    replacements = []
    legacy_vector = "[1," + ",".join(["0"] * (m4.EMBEDDING_DIMENSIONS - 1)) + "]"
    with connect_disposable(ADMIN) as operator, connect_disposable(MIGRATOR) as migrator:
        operator.autocommit = True
        operator.execute("CREATE TABLE storage.objects (bucket_id text, name text, PRIMARY KEY (bucket_id, name))")
        for key, (title, _) in CORPUS.items():
            pdf = knowledge_pdf(key)
            digest = sha256(pdf).hexdigest()
            doc = insert_contract_fixture_row(migrator, "documents", organization_id=manager.organization_id,
                                              kind="knowledge", title=title, created_by=manager.profile_id)
            old = ObjectIdentity(manager.organization_id, doc, uuid4())
            insert_contract_fixture_row(
                migrator, "document_versions", id=old.version_id, organization_id=manager.organization_id,
                document_id=doc, kind="knowledge", version_no=1, bucket=BUCKET, object_key=old.key,
                sha256=digest, byte_size=len(pdf), status="indexed", page_count=2, is_active=True,
                embedding_model=m4.EMBEDDING_MODEL, embedding_dimensions=m4.EMBEDDING_DIMENSIONS,
                embedding_format=m4.EMBEDDING_FORMAT,
            )
            for ordinal, chunk in enumerate(chunk_pdf(parse_pdf(pdf)), 1):
                migrator.execute("""
                    INSERT INTO clientlaunch.document_chunks
                    (organization_id,document_version_id,ordinal,page_start,page_end,section,chunk_text,embedding)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s::extensions.vector(768))
                """, (manager.organization_id, old.version_id, ordinal, chunk.page, chunk.page, chunk.section,
                      chunk.text, legacy_vector))
            operator.execute("INSERT INTO storage.objects VALUES (%s,%s)", (BUCKET, old.key))
            objects[old] = pdf
            sources[str(old.version_id)] = [str(doc), old.key, digest]
            replacement = document_processing.upload_identity(manager, runner._upload_key(doc, digest), doc,
                                                              None, pdf, knowledge=True)
            replacements.append(replacement.object)

    monkeypatch.setattr(runtime_db, "create_runtime_engine", lambda _settings: create_engine(
        disposable_url(RUNTIME), poolclass=NullPool, hide_parameters=True,
    ))

    async def verify(_settings, token):
        assert token == "synthetic"
        return AuthenticatedIdentity(manager.auth_user_id)

    interrupted_upload, interrupted_index = True, True

    class Storage:
        async def download(self, identity):
            return objects.get(identity)

        async def upload(self, identity, data):
            nonlocal interrupted_upload
            assert identity not in objects and identity in replacements
            objects[identity] = data
            operator.execute("INSERT INTO storage.objects VALUES (%s,%s)", (BUCKET, identity.key))
            if identity == replacements[1] and interrupted_upload:
                interrupted_upload = False
                raise asyncio.CancelledError

    class IndexStorage(Storage):
        async def download(self, identity):
            nonlocal interrupted_index
            if identity == replacements[1] and interrupted_index:
                interrupted_index = False
                raise DocumentError(409, "execution_interrupted")
            return await super().download(identity)

    @asynccontextmanager
    async def storage(_settings):
        yield Storage()

    @asynccontextmanager
    async def index_storage(_settings):
        yield IndexStorage()

    monkeypatch.setattr(authentication, "verify_access_token", verify)
    monkeypatch.setattr(document_processing, "open_document_storage", storage)
    monkeypatch.setattr(knowledge, "open_document_storage", index_storage)
    app = create_app(settings)

    async def exercise():
        historical = m4._checked_corpus(operator, atlas, sources, historical=True, check_audit=False)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://in-process", trust_env=False,
            headers={"Authorization": "Bearer synthetic"},
        ) as http:
            first_old = next(iter(objects))
            digest = sources[str(first_old.version_id)][2]
            old_key = uuid5(runner._NONCE_SCOPE, f"{first_old.document_id}:{digest}:{PROFILE[2]}")
            with pytest.raises(m4.ManagerError, match=r"HTTP 400 \(upload_key_required\)"):
                await m4._request(http, "POST", f"{m4.KNOWLEDGE}/{first_old.document_id}/versions", (200, 201),
                                  headers={"Idempotency-Key": str(old_key)},
                                  files={"file": ("knowledge.pdf", objects[first_old], "application/pdf")})
            assert len(objects) == 8

            with pytest.raises(asyncio.CancelledError):
                await runner.reindex(http, operator, atlas, {"versions": sources}, manager)
            assert len(objects) == 10
            assert operator.execute("SELECT status FROM clientlaunch.document_versions WHERE id=ANY(%s)",
                                    ([item.version_id for item in replacements],)).fetchall() == [("indexed",)]
            with pytest.raises(m4.ManagerError, match=r"HTTP 409 \(execution_interrupted\)"):
                await runner.reindex(http, operator, atlas, {"versions": sources}, manager)
            with pytest.raises(m4.ManagerError, match="knowledge_index_busy"):
                await runner.reindex(http, operator, atlas, {"versions": sources}, manager)
            assert len(objects) == 10
            assert operator.execute("""
                UPDATE clientlaunch.document_versions SET updated_at=now()-%s
                WHERE id=%s AND status='processing' AND processing_token IS NOT NULL RETURNING id
            """, (INDEX_CLAIM_TIMEOUT, replacements[1].version_id)).fetchone() == (replacements[1].version_id,)

            versions, passages = await runner.reindex(http, operator, atlas, {"versions": sources}, manager)
            assert set(versions) == {str(item.version_id) for item in replacements} and len(passages) == 16
            assert await runner.reindex(http, operator, atlas, {"versions": sources}, manager) == (versions, passages)
            assert len(objects) == 16
            assert m4._checked_corpus(operator, atlas, sources, historical=True, check_audit=False) == historical
            citation_id = next(iter(historical))
            assert (await m4._request(http, "GET", f"{m4.KNOWLEDGE}/chunks/{citation_id}")).json() == historical[citation_id]

            journal = tmp_path / "bge-retrieval.json"
            queries = []

            async def interrupt_retrieval(request):
                queries.append(json.loads(request.content)["query"])
                if len(queries) == 3:
                    raise httpx.ReadError("synthetic interruption", request=request)

            http.event_hooks["request"].append(interrupt_retrieval)
            with pytest.raises(httpx.ReadError):
                await m4._collect_rankings(http, journal, {}, None, passages, 1)
            saved = json.loads(journal.read_bytes())
            assert set(saved["retrieval_rankings"]) == {"1", "2"}
            ranked = await m4._collect_rankings(http, journal, saved, None, passages, 1)
            assert queries == [q for q, _ in RETRIEVAL_CASES[:3]] + [q for q, _ in RETRIEVAL_CASES[2:]]
            assert m4._evaluate_rankings(ranked, 1) >= 13

    with connect_disposable(ADMIN) as operator:
        operator.autocommit = True
        asyncio.run(exercise())
        assert operator.execute("""
            SELECT count(*) FILTER (WHERE embedding::text=%s), count(*) FILTER (WHERE embedding_bge IS NOT NULL)
            FROM clientlaunch.document_chunks
        """, (legacy_vector,)).fetchone() == (16, 16)
        assert operator.execute("""
            SELECT event_type,count(*) FROM clientlaunch.audit_events
            WHERE event_type LIKE 'knowledge_%' GROUP BY event_type ORDER BY event_type
        """).fetchall() == [("knowledge_index_claimed", 8), ("knowledge_index_published", 8),
                            ("knowledge_index_recovered", 1), ("knowledge_version_linked", 8)]


def test_disposable_atlas_duration_correction_and_reconciliation(review_runtime, monkeypatch):
    from time import time
    from unittest.mock import Mock

    from app import contract_processing
    from app.contract_analysis.workflow import analyze_contract
    from backend.scripts import verify_integration as runner
    from backend.scripts.synthetic_sows import atlas_sow
    from backend.tests.test_verify_contract_cycle import atlas_response

    _, engine, (manager, _), (first, _), _, _ = review_runtime
    pdf, nonce = atlas_sow(), uuid4()
    parsed = parse_pdf(pdf)
    sow = first["sow_version_id"]
    start = date(2027, 4, 5)
    with connect_disposable(MIGRATOR) as db:
        db.execute("UPDATE clientlaunch.clients SET name='Atlas Logistics' WHERE id=%s", (first["client_id"],))
        db.execute("UPDATE clientlaunch.document_versions SET sha256=%s,byte_size=%s,page_count=%s WHERE id=%s",
                   (parsed.sha256, parsed.byte_length, parsed.page_count, sow))
    initiation = ContractRecords(engine, manager).create(nonce, first["client_id"], sow, requested_start=start)
    with extraction_advance(engine, manager, initiation.id) as advance:
        source = advance.source_for(parsed)
        model = Mock()
        model.bind.return_value.invoke.return_value = atlas_response(source, omit=("timeline",))
        initial = advance.complete(parsed, analyze_contract(source, model))
    assert runner.evaluation_summary(runner.m4.evaluate_atlas(initial.facts, corrected=True))["missing"] == ["duration"]
    monkeypatch.setattr(runner.m4, "CLIENT_ID", first["client_id"])
    monkeypatch.setattr(runtime_db, "create_runtime_engine", lambda _: create_engine(disposable_url(RUNTIME), poolclass=NullPool))

    async def verify(_, token):
        assert token == "synthetic"
        return AuthenticatedIdentity(manager.auth_user_id)

    class Storage:
        async def download(self, identity):
            assert identity.version_id == sow and identity.organization_id == manager.organization_id
            return pdf

    @asynccontextmanager
    async def storage(_):
        yield Storage()

    monkeypatch.setattr(authentication, "verify_access_token", verify)
    monkeypatch.setattr(contract_processing, "open_document_storage", storage)
    path = f"/api/v1/initiations/{initiation.id}"
    auth = {"Authorization": "Bearer synthetic"}
    headers = auth | {"Idempotency-Key": str(uuid4())}
    text = "The project duration is six weeks."
    body = {"expected_revision_id": str(initial.id), "correction": {"project_duration": {"page": 1, "text": text}}}
    with TestClient(create_app(Settings(_env_file=None))) as http:
        original = http.get(f"{path}/revisions/{initial.id}", headers=auth).json()
        unsupported = body | {"correction": {"project_duration": {"page": 1, "text": "The project duration is seven weeks."}}}
        assert http.post(f"{path}/revisions", headers=headers, json=unsupported).json() == {"detail": {"code": "invalid_evidence"}}
        saved = http.post(f"{path}/revisions", headers=headers, json=body)
        assert saved.status_code == 201, saved.json()
        corrected = saved.json()["revision_id"]
        assert saved.json()["revision_no"] == 2 and saved.json()["pending_action"] == "contract_review"
        replay = http.post(f"{path}/revisions", headers=headers, json=body)
        assert replay.status_code == 200 and replay.json()["revision_id"] == corrected
        revision = http.get(f"{path}/revisions/{corrected}", headers=auth).json()
        duration, = [entry for entry in revision["facts"]["timeline"] if entry["kind"] == "duration"]
        assert (duration["amount"], duration["unit"], duration["target_id"]) == (6, "weeks", None)
        evidence = {span["id"]: span for span in revision["evidence"]["spans"]}
        assert evidence[duration["evidence_ids"][0]]["quotation"] == text
        prior_spans = [(span["page"], span["start"], span["end"], span["quotation"]) for span in original["evidence"]["spans"]]
        updated_spans = [(span["page"], span["start"], span["end"], span["quotation"]) for span in evidence.values()]
        assert set(prior_spans) < set(updated_spans) and len(updated_spans) == len(prior_spans) + 1
        assert http.get(f"{path}/revisions/{initial.id}", headers=auth).json() == original

        receipt = {"phase": "fresh-extract_pending", "initiation_id": str(initiation.id), "initiation_key": str(nonce),
                   "requested_start": start.isoformat(), "provider_debits": {"fresh-extract": {
                       "groq_requests": 1, "groq_completion_ceiling": runner.GROQ_EXTRACTION_TOKENS,
                       "last_groq_reservation": time(),
                   }}}
        atlas = {"initiation_id": str(uuid4()), "version_id": str(sow), "sha256": parsed.sha256}
        args = Namespace(contract=corrected, ci_sha="verified-successor")
        with connect_disposable(ADMIN) as db, pytest.raises(runner.m4.ManagerError, match="Confirm the corrected"):
            db.execute("SET TRANSACTION READ ONLY")
            runner._reconcile_fresh(db, args, atlas, receipt)
        confirm = auth | {"Idempotency-Key": str(uuid4())}
        assert http.post(f"{path}/review", headers=confirm,
                         json={"expected_revision_id": str(initial.id), "confirm": True}).status_code == 409
        accepted = http.post(f"{path}/review", headers=confirm, json={"expected_revision_id": corrected, "confirm": True})
        assert accepted.status_code == 200 and accepted.json()["stage"] == "planning"
        status = http.get(path, headers=auth).json()
        assert (status["current_revision_id"], status["advance_attempts"], status["workflow_status"]) == (corrected, 1, "ready")
    with connect_disposable(ADMIN) as db:
        db.execute("SET TRANSACTION READ ONLY")
        recovered = runner._reconcile_fresh(db, args, atlas, receipt)
        assert (recovered["phase"], recovered["contract_id"], recovered["extracted_contract_id"]) == (
            "confirm-fresh", corrected, str(initial.id),
        )
        assert "provider_debits" not in recovered and receipt["phase"] == "fresh-extract_pending"
        assert db.execute("SELECT count(*) FROM clientlaunch.audit_events WHERE initiation_id=%s",
                          (initiation.id,)).fetchone() == (5,)


def test_disposable_manager_review_api(review_runtime, monkeypatch):
    from app import contract_processing

    _, engine, (manager, other), (first, _), _, parsed = review_runtime
    row, initial = start_reviewable(engine, manager, first, parsed, empty_candidate())
    monkeypatch.setattr(runtime_db, "create_runtime_engine", lambda _settings: create_engine(
        disposable_url(RUNTIME), poolclass=NullPool, hide_parameters=True,
    ))
    active = True
    revoke = False

    async def verify(_settings, token):
        if token == "other":
            return AuthenticatedIdentity(other.auth_user_id)
        if token != "manager" or not active:
            raise InvalidAccessToken("synthetic rejection")
        return AuthenticatedIdentity(manager.auth_user_id)

    class Storage:
        async def download(self, identity):
            nonlocal active
            assert identity.organization_id == manager.organization_id
            assert identity.version_id == initial.evidence.sow_version_id
            if revoke:
                active = False
            return synthetic_sows()[0]

    @asynccontextmanager
    async def storage(_settings):
        yield Storage()

    monkeypatch.setattr(authentication, "verify_access_token", verify)
    monkeypatch.setattr(contract_processing, "open_document_storage", storage)
    path = f"/api/v1/initiations/{row.id}"
    review_body = {"expected_revision_id": str(initial.id), "confirm": True}
    correction_body = {"expected_revision_id": str(initial.id), "correction": {
        "facts": [
            {"kind": "objectives", "value": OBJECTIVE, "quotation": {"page": 1, "text": OBJECTIVE}},
            {"kind": "scope_inclusions", "value": SCOPE, "quotation": {"page": 1, "text": SCOPE}},
        ],
        "manager_dates": {"commencement": "2027-01-04"},
    }}
    credentials = {"Authorization": "Bearer manager"}
    confirm_headers = credentials | {"Idempotency-Key": str(uuid4())}
    correction_headers = credentials | {"Idempotency-Key": str(uuid4())}
    with TestClient(create_app(Settings(_env_file=None))) as http:
        foreign_headers = confirm_headers | {"Authorization": "Bearer other"}
        assert http.post(path + "/review", headers=foreign_headers, json=review_body).json() == {
            "detail": {"code": "not_found"},
        }
        assert http.post(f"/api/v1/initiations/{uuid4()}/review", headers=foreign_headers,
                         json=review_body).status_code == 404
        assert http.post(path + "/review", headers=confirm_headers, json={
            **review_body, "expected_revision_id": str(uuid4()),
        }).status_code == 404
        routed = http.post(path + "/review", headers=confirm_headers, json=review_body)
        assert routed.status_code == 200 and routed.headers["cache-control"] == "no-store"
        assert (routed.json()["workflow_status"], routed.json()["stage"], routed.json()["pending_action"]) == (
            "waiting", "clarification", "clarification",
        )
        assert http.post(path + "/review", headers=confirm_headers, json=review_body).json() == routed.json()
        assert http.post(path + "/revisions", headers=confirm_headers, json=correction_body).json() == {
            "detail": {"code": "idempotency_conflict"},
        }
        revoke = True
        denied = http.post(path + "/revisions", headers=correction_headers, json=correction_body)
        assert denied.status_code == 401 and denied.headers["cache-control"] == "no-store"
        active, revoke = True, False
        created = http.post(path + "/revisions", headers=correction_headers, json=correction_body)
        assert created.status_code == 201 and created.headers["cache-control"] == "no-store"
        result = created.json()
        current_id = result["revision_id"]
        assert (result["revision_no"], result["stage"], result["pending_action"]) == (2, "contract", "contract_review")
        assert http.post(path + "/revisions", headers=correction_headers, json=correction_body).json() == result
        assert http.post(path + "/review", headers=confirm_headers, json=review_body).json() == {
            "detail": {"code": "revision_changed"},
        }
        assert http.post(path + "/revisions", headers=correction_headers, json={
            **correction_body, "expected_revision_id": current_id,
        }).status_code == 409
        fresh_headers = credentials | {"Idempotency-Key": str(uuid4())}
        approved = http.post(path + "/review", headers=fresh_headers,
                             json={**review_body, "expected_revision_id": current_id})
        assert approved.status_code == 200, approved.json()
        assert (approved.json()["workflow_status"], approved.json()["stage"], approved.json()["pending_action"]) == (
            "ready", "planning", None,
        )
        snapshot = http.get(created.headers["location"], headers=credentials).json()
        [evidence] = [span for span in snapshot["evidence"]["spans"] if span["source"] == "manager_input"]
        assert evidence["revision_id"] == current_id and evidence["recorded_by"] == str(manager.profile_id)
        assert snapshot["evidence"]["sha256"] == parsed.sha256
        assert snapshot["facts"]["gates"] == {"planning_blocked": False, "scheduling_blocked": True,
                                               "approval_blocked": True}
        scope = next(fact for fact in snapshot["facts"]["facts"] if fact["kind"] == "scope_inclusions")
        shortened = http.post(path + "/revisions", headers=credentials | {"Idempotency-Key": str(uuid4())}, json={
            "expected_revision_id": current_id, "correction": {"facts": [{
                "item_id": scope["id"], "kind": scope["kind"], "value": "Nexora will audit shipment history",
                "quotation": {"page": 1, "text": SCOPE},
            }]},
        })
        assert shortened.status_code == 422 and shortened.json() == {"detail": {"code": "unresolved_contract_issue"}}
        assert shortened.headers["cache-control"] == "no-store"
        assert http.get(path, headers=credentials).json()["current_revision_id"] == current_id
        next_edit = http.post(path + "/revisions", headers=credentials | {"Idempotency-Key": str(uuid4())}, json={
            "expected_revision_id": current_id, "correction": {"manager_dates": {"deadline": "2027-03-15"}},
        })
        assert next_edit.status_code == 201 and next_edit.json()["pending_action"] == "contract_review"
        replay = http.post(path + "/review", headers=fresh_headers,
                           json={**review_body, "expected_revision_id": current_id})
        assert replay.status_code == 409 and replay.json() == {"detail": {"code": "revision_changed"}}
        assert replay.headers["location"] == path
        assert http.post(path + "/revisions", headers=correction_headers, json=correction_body).json() == result
        latest = http.get(path, headers=credentials).json()
        assert latest["current_revision_id"] == next_edit.json()["revision_id"]
        assert (latest["workflow_status"], latest["stage"], latest["pending_action"]) == (
            "waiting", "contract", "contract_review",
        )
        history = http.get(path + "/revisions?limit=2", headers=credentials)
        assert history.status_code == 200 and history.json()["has_more"] is True
        assert [(item["id"], item["revision_no"], item["source"]) for item in history.json()["items"]] == [
            (latest["current_revision_id"], 3, "manager_edit"), (current_id, 2, "manager_edit"),
        ]
        older = http.get(path + "/revisions?limit=2&offset=2", headers=credentials).json()
        assert older["has_more"] is False
        assert [(item["id"], item["source"]) for item in older["items"]] == [(str(initial.id), "extraction")]
        foreign = http.get(path + "/revisions", headers=foreign_headers)
        missing = http.get(f"/api/v1/initiations/{uuid4()}/revisions", headers=foreign_headers)
        assert foreign.status_code == missing.status_code == 404
        assert foreign.json() == missing.json() == {"detail": {"code": "not_found"}}
    assert ContractRecords(engine, manager).get_revision(row.id, initial.id) == initial
    with connect_disposable(RUNTIME) as db:
        assert db.execute("SELECT source, created_by FROM clientlaunch.contract_revisions "
                          "WHERE initiation_id=%s ORDER BY revision_no", (row.id,)).fetchall() == [
            ("extraction", None), ("manager_edit", manager.profile_id), ("manager_edit", manager.profile_id),
        ]
        assert db.execute("SELECT object_id FROM clientlaunch.audit_events WHERE initiation_id=%s "
                          "AND event_type='contract_confirmed' ORDER BY created_at", (row.id,)).fetchall() == [
            (initial.id,), (UUID(current_id),),
        ]


def test_disposable_review_fences_concurrency_and_rolls_back(review_runtime, monkeypatch):
    from app.contract_analysis.review import Correction

    _, engine, (manager, _), (first, _), _, parsed = review_runtime
    row, initial = start_reviewable(engine, manager, first, parsed)
    records = ContractRecords(engine, manager)
    confirmation_waiting, continue_confirmation = Event(), Event()
    correction = ReviewCommand(initial.id, uuid4(), Correction.model_validate({
        "manager_dates": {"commencement": "2027-01-04"},
    }))

    def delayed_refresh():
        confirmation_waiting.set()
        assert continue_confirmation.wait(5)

    with ThreadPoolExecutor(max_workers=1) as pool:
        confirmation = pool.submit(execute_review, engine, manager, row.id, ReviewCommand(initial.id, uuid4()),
                                   lambda _: parsed, delayed_refresh)
        try:
            assert confirmation_waiting.wait(5)
            revised = execute_review(engine, manager, row.id, correction, lambda _: parsed, lambda: None)
        finally:
            continue_confirmation.set()
        with pytest.raises(ContractError, match="revision_changed"):
            confirmation.result(timeout=5)
    assert records.get(row.id).stage == "contract"
    assert records.get_revision(row.id).id == revised.revision_id

    def revoke_manager():
        with connect_disposable(MIGRATOR) as db:
            db.execute("UPDATE clientlaunch.profiles SET is_active=false WHERE id=%s", (manager.profile_id,))

    review = ReviewCommand(revised.revision_id, uuid4())
    with pytest.raises(ContractError, match="application_access_denied"):
        execute_review(engine, manager, row.id, review, lambda _: parsed, revoke_manager)
    with connect_disposable(MIGRATOR) as db:
        db.execute("UPDATE clientlaunch.profiles SET is_active=true WHERE id=%s", (manager.profile_id,))

    def fail_audit(*args, **kwargs):
        contract_records.audit(*args, **kwargs)
        raise ContractError("synthetic_transaction_failure")

    with monkeypatch.context() as patch:
        patch.setattr(contract_review, "audit", fail_audit)
        next_edit = ReviewCommand(revised.revision_id, uuid4(), Correction.model_validate({
            "manager_dates": {"deadline": "2027-03-15"},
        }))
        for attempt in (review, next_edit):
            with pytest.raises(ContractError, match="synthetic_transaction_failure"):
                execute_review(engine, manager, row.id, attempt, lambda _: parsed, lambda: None)
            assert records.get(row.id).pending_action == "contract_review"
            assert records.get_revision(row.id).id == revised.revision_id

    sync = Barrier(2)

    def confirm(_):
        return execute_review(engine, manager, row.id, review, lambda _: parsed, lambda: sync.wait(timeout=5))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(confirm, range(2)))
    assert sorted(result.replay for result in results) == [False, True]
    assert all(result.stage == "planning" and result.revision_id == revised.revision_id for result in results)
    assert [event for event, _ in contract_audit_events(row.id)] == [
        "initiation_created", "extraction_claimed", "extraction_completed", "contract_corrected", "contract_confirmed",
    ]


def test_disposable_manager_review_permissions_are_column_only(contract_runtime, tmp_path, monkeypatch):
    config = contract_runtime[0]
    historical_migration_view(config, tmp_path, monkeypatch,
                              (REVISION, DOCUMENT_REVISION, UPLOAD_REVISION, CONTRACT_REVISION,
                               CONTRACT_PERMISSIONS, REVIEW_PERMISSIONS), (*DOCUMENT_TABLES, *CONTRACT_TABLES))
    parent_acl = existing_contract_acl_snapshot()
    parent_protected = protected_inventory(), protected_grants_snapshot()
    parent_columns = contract_runtime_column_grants()
    command.upgrade(config, REVIEW_PERMISSIONS)
    assert existing_contract_acl_snapshot() == parent_acl
    assert (protected_inventory(), protected_grants_snapshot()) == parent_protected
    assert contract_runtime_column_grants() == parent_columns | {
        ("contract_revisions", "created_by", "INSERT", False), ("initiations", "stage", "UPDATE", False),
    }
    with connect_disposable(RUNTIME) as db:
        assert db.execute(
            "SELECT has_column_privilege('clientlaunch.contract_revisions','created_by','INSERT'), "
            "has_column_privilege('clientlaunch.initiations','stage','UPDATE')",
        ).fetchone() == (True, True)
        for statement in (
            "UPDATE clientlaunch.initiations SET client_id=client_id",
            "UPDATE clientlaunch.contract_revisions SET facts=facts",
            "UPDATE clientlaunch.audit_events SET details=details",
            "DELETE FROM clientlaunch.contract_revisions", "TRUNCATE clientlaunch.audit_events",
            "CREATE TABLE clientlaunch.forbidden (id int)",
        ):
            with pytest.raises(errors.InsufficientPrivilege), db.transaction():
                db.execute(statement)
    config.cmd_opts.x = []
    command.current(config, check_heads=True)
    command.check(config)
    config.cmd_opts.x = ["apply=true"]
    command.downgrade(config, CONTRACT_PERMISSIONS)
    assert contract_runtime_column_grants() == parent_columns
    assert existing_contract_acl_snapshot() == parent_acl
    assert (protected_inventory(), protected_grants_snapshot()) == parent_protected
    with connect_disposable(RUNTIME) as db:
        assert db.execute(
            "SELECT has_column_privilege('clientlaunch.contract_revisions','created_by','INSERT'), "
            "has_column_privilege('clientlaunch.initiations','stage','UPDATE')",
        ).fetchone() == (False, False)


def test_disposable_contract_runtime_creation_completion_and_grants(contract_runtime, monkeypatch, tmp_path):
    config, engine, (manager, other), (first, second), knowledge, parsed = contract_runtime
    records = ContractRecords(engine, manager)
    nonce = uuid4()
    # Even a runtime engine with a stricter default must replay after waiting for the creation lock.
    contender_engine = create_engine(disposable_url(RUNTIME), poolclass=NullPool, hide_parameters=True,
                                     isolation_level="REPEATABLE READ")
    start = Barrier(2)
    write_audit = contract_records.audit

    def check_isolation(session, *args, **kwargs):
        assert session.scalar(text("SHOW transaction_isolation")) == "read committed"
        write_audit(session, *args, **kwargs)

    monkeypatch.setattr(contract_records, "audit", check_isolation)

    def create_concurrently(deadline):
        contender = ContractRecords(contender_engine, manager)
        start.wait(timeout=5)
        return contender.create(nonce, first["client_id"], first["sow_version_id"], requested_deadline=deadline)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            created, replay = pool.map(create_concurrently, (None, None))
        assert replay.id == created.id
        assert contract_audit_events(created.id) == [("initiation_created", {})]
    finally:
        contender_engine.dispose()
    assert create_contract(records, first, nonce).id == created.id
    with pytest.raises(ContractError, match="idempotency_conflict"):
        records.create(nonce, first["client_id"], first["sow_version_id"], requested_deadline=date(2027, 4, 1))
    for client, source, code in ((second["client_id"], first["sow_version_id"], "client_not_found"),
                                 (first["client_id"], second["sow_version_id"], "sow_not_eligible"),
                                 (first["client_id"], knowledge, "sow_not_eligible")):
        with pytest.raises(ContractError, match=code):
            records.create(uuid4(), client, source)
    with pytest.raises(ContractError, match="initiation_not_found"):
        ContractRecords(engine, other).get(created.id)
    assert records.get_revision(created.id) is None
    with extraction_advance(engine, manager, created.id) as advance:
        completed = advance.complete(parsed, contract_outcome(advance, parsed))
        with pytest.raises(ContractError, match="stale_execution_claim"):
            advance.complete(parsed, contract_outcome(advance, parsed))
    assert records.get_revision(created.id) == records.get_revision(created.id, completed.id) == completed
    with pytest.raises(ContractError, match="revision_not_found"):
        records.get_revision(created.id, uuid4())
    waiting = records.get(created.id)
    assert (waiting.workflow_status, waiting.stage, waiting.pending_action, waiting.advance_id, waiting.advance_started_at
            ) == ("waiting", "contract", "contract_review", None, None)
    assert [event for event, _ in contract_audit_events(created.id)] == [
        "initiation_created", "extraction_claimed", "extraction_completed",
    ]
    assert contract_runtime_column_grants() == {
        (table, column, "INSERT", False) for table, cols in CONTRACT_INSERT.items() for column in cols
    } | {("initiations", column, "UPDATE", False) for column in CONTRACT_UPDATE}
    with connect_disposable(RUNTIME) as db:
        for statement in (
            "UPDATE clientlaunch.initiations SET client_id=client_id",
            "UPDATE clientlaunch.initiations SET stage='planning'",
            "UPDATE clientlaunch.contract_revisions SET facts=facts",
            "INSERT INTO clientlaunch.contract_revisions (created_by) VALUES (NULL)",
            "UPDATE clientlaunch.audit_events SET details=details",
            "DELETE FROM clientlaunch.initiations", "TRUNCATE clientlaunch.audit_events",
            "CREATE TABLE clientlaunch.forbidden (id int)",
        ):
            with pytest.raises(errors.InsufficientPrivilege), db.transaction():
                db.execute(statement)
    historical_migration_view(config, tmp_path, monkeypatch,
                              (REVISION, DOCUMENT_REVISION, UPLOAD_REVISION, CONTRACT_REVISION, CONTRACT_PERMISSIONS),
                              (*DOCUMENT_TABLES, *CONTRACT_TABLES))
    config.cmd_opts.x = []
    command.current(config, check_heads=True)
    command.check(config)
    config.cmd_opts.x = ["apply=true"]
    command.downgrade(config, CONTRACT_REVISION)
    assert_contract_runtime_read_only()
    assert records.get_revision(created.id).id == completed.id


def test_disposable_contract_execution_contention_and_explicit_recovery(contract_runtime, monkeypatch):
    _, engine, (manager, other), (first, second), _, parsed = contract_runtime
    from backend.scripts import verify_contract_pooler

    def verify_disposable_runtime(db, _parameters, role):
        assert role == RUNTIME
        assert db.execute("SELECT session_user, current_user, current_database(), current_setting('transaction_read_only')"
                          ).fetchone() == (RUNTIME, RUNTIME, disposable_url(RUNTIME).database, "on")

    diagnostic_engine = create_engine(disposable_url(RUNTIME), poolclass=NullPool, hide_parameters=True)
    try:
        # The disposable server has no hosted TLS. Exercise the real read-only lock, disconnect and stale-handle paths.
        with monkeypatch.context() as patch:
            patch.setattr(verify_contract_pooler.bootstrap, "verify_session", verify_disposable_runtime)
            verify_contract_pooler.verify_sessions(diagnostic_engine, {})
    finally:
        diagnostic_engine.dispose()

    records = ContractRecords(engine, manager)
    created = create_contract(records, first)
    unrelated = create_contract(ContractRecords(engine, other), second)

    def competing_claim():
        with pytest.raises(ContractError, match="execution_busy"):
            with extraction_advance(engine, other, unrelated.id):
                pytest.fail("Another session owns the global lock")

    with extraction_advance(engine, manager, created.id) as abandoned:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(competing_claim).result()
        with pytest.raises(ContractError, match="execution_busy"):
            with extraction_advance(engine, manager, created.id, recover_advance_id=abandoned.advance_id):
                pytest.fail("Explicit recovery cannot bypass the active session lock")
        with connect_disposable(ADMIN) as db:
            assert db.execute("SELECT xact_start IS NULL FROM pg_stat_activity WHERE pid=%s", (abandoned._pid,)
                              ).fetchone() == (True,)
            assert db.execute("SELECT pg_terminate_backend(%s, 5000)", (abandoned._pid,)).fetchone() == (True,)
        with pytest.raises(ContractError, match="database_unavailable|execution_session_lost"):
            abandoned.fail("execution_failed")
    with pytest.raises(ContractError, match="execution_recovery_required"):
        with extraction_advance(engine, other, unrelated.id):
            pytest.fail("An abandoned durable claim blocks unrelated execution")
    with pytest.raises(ContractError, match="stale_execution_claim"):
        with extraction_advance(engine, manager, created.id, recover_advance_id=uuid4()):
            pytest.fail("Recovery requires the exact old advance ID")
    with extraction_advance(engine, manager, created.id, recover_advance_id=abandoned.advance_id) as recovered:
        assert recovered.advance_id != abandoned.advance_id
        with pytest.raises(ContractError, match="execution_session_lost"):
            abandoned.complete(parsed, contract_outcome(abandoned, parsed))
    with pytest.raises(ContractError, match="extraction_attempts_exhausted"):
        with extraction_advance(engine, manager, created.id, recover_advance_id=recovered.advance_id):
            pytest.fail("Recovery has no remaining attempt")
    exhausted = records.get(created.id)
    assert (exhausted.advance_attempts, exhausted.workflow_status, exhausted.advance_id,
            exhausted.last_error_code) == (2, "failed", None, "extraction_attempts_exhausted")
    with extraction_advance(engine, other, unrelated.id) as next_attempt:
        outcome = contract_outcome(next_attempt, parsed)
        # Losing the advisory lock on the same backend PID still invalidates the durable write handle.
        with next_attempt._connection.begin():
            next_attempt._connection.exec_driver_sql("SELECT pg_catalog.pg_advisory_unlock_all()")
        with pytest.raises(ContractError, match="execution_session_lost"):
            next_attempt.complete(parsed, outcome)
        with pytest.raises(ContractError, match="execution_session_lost"):
            next_attempt.fail("execution_failed")
    other_records = ContractRecords(engine, other)
    assert other_records.get_revision(unrelated.id) is None
    assert other_records.get(unrelated.id).advance_id == next_attempt.advance_id
    with extraction_advance(engine, other, unrelated.id, recover_advance_id=next_attempt.advance_id) as recovered_other:
        recovered_other.fail("provider secret must not be recorded")
    assert ContractRecords(engine, other).get(unrelated.id).last_error_code == "execution_failed"


def test_disposable_contract_completion_rollback_and_revoked_authorization(contract_runtime, monkeypatch):
    _, engine, (manager, _), (first, _), _, parsed = contract_runtime
    records = ContractRecords(engine, manager)
    created = create_contract(records, first)
    with extraction_advance(engine, manager, created.id) as advance:
        outcome = contract_outcome(advance, parsed)
        with connect_disposable(MIGRATOR) as db:
            db.execute("UPDATE clientlaunch.profiles SET is_active=false WHERE id=%s", (manager.profile_id,))
        with pytest.raises(ContractError, match="application_access_denied"):
            with extraction_advance(engine, manager, uuid4()):
                pytest.fail("An inactive manager cannot acquire or inspect runner state")
        with pytest.raises(ContractError, match="application_access_denied"):
            advance.complete(parsed, outcome)
        with connect_disposable(MIGRATOR) as db:
            db.execute("UPDATE clientlaunch.profiles SET is_active=true WHERE id=%s", (manager.profile_id,))
        invalid = outcome.model_copy(deep=True)
        invalid.evidence.sow_version_id = uuid4()
        with pytest.raises(ContractError, match="source_snapshot_mismatch"):
            advance.complete(parsed, invalid)
        with connect_disposable(MIGRATOR) as db:
            db.execute("UPDATE clientlaunch.initiations SET advance_id=%s WHERE id=%s", (uuid4(), created.id))
        with pytest.raises(ContractError, match="stale_execution_claim"):
            advance.complete(parsed, outcome)
        with connect_disposable(MIGRATOR) as db:
            db.execute("UPDATE clientlaunch.initiations SET advance_id=%s WHERE id=%s", (advance.advance_id, created.id))

        def fail_audit(*_args, **_kwargs):
            raise RuntimeError("synthetic audit outage")

        with monkeypatch.context() as patch:
            patch.setattr(contract_execution, "audit", fail_audit)
            with pytest.raises(RuntimeError, match="synthetic audit outage"):
                advance.complete(parsed, outcome)
        assert records.get_revision(created.id) is None
        assert records.get(created.id).advance_id == advance.advance_id
        assert [event for event, _ in contract_audit_events(created.id)] == ["initiation_created", "extraction_claimed"]
        advance.fail("invalid_evidence")
    assert records.get(created.id).workflow_status == "failed"


@pytest.mark.parametrize("resume_failed", [False, True])
def test_disposable_atlas_verification_cycle(review_runtime, monkeypatch, tmp_path, resume_failed):
    import asyncio
    import json
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock

    import httpx

    from app import contract_processing
    from app.contract_analysis import workflow
    from app.contract_analysis.schemas import ManagerInputsV1, TrustedSourceV1
    from backend.scripts import verify_contract_cycle as cycle
    from backend.tests.test_verify_contract_cycle import atlas_response

    _, engine, (manager, _), (first, second), knowledge, _ = review_runtime
    objects = {}
    with connect_disposable(MIGRATOR) as db:
        db.execute("UPDATE clientlaunch.clients SET name='Atlas Logistics' WHERE id=%s", (first["client_id"],))
        if resume_failed:
            # Reproduce the hosted inventory using only disposable fixture rows.
            for version in (second["sow_version_id"], knowledge):
                document = db.execute("DELETE FROM clientlaunch.document_versions WHERE id=%s RETURNING document_id",
                                      (version,)).fetchone()[0]
                db.execute("DELETE FROM clientlaunch.documents WHERE id=%s", (document,))
            first_version = first["sow_version_id"]
            document = db.execute("SELECT document_id FROM clientlaunch.document_versions WHERE id=%s",
                                  (first_version,)).fetchone()[0]
            second_version = uuid4()
            retained = ObjectIdentity(manager.organization_id, document, second_version)
            first_pdf, second_pdf = synthetic_sows()
            second_parsed = parse_pdf(second_pdf)
            insert_contract_fixture_row(
                db, "document_versions", id=second_version, organization_id=manager.organization_id,
                document_id=document, kind="sow", version_no=2, bucket=BUCKET, object_key=retained.key,
                sha256=second_parsed.sha256, byte_size=second_parsed.byte_length,
                status="parsed", page_count=second_parsed.page_count,
            )
            objects.update({ObjectIdentity(manager.organization_id, document, first_version): first_pdf,
                            retained: second_pdf})
    monkeypatch.setattr(cycle, "CLIENT_ID", first["client_id"])

    def runtime(_settings):
        return create_engine(disposable_url(RUNTIME), poolclass=NullPool, hide_parameters=True)

    monkeypatch.setattr(runtime_db, "create_runtime_engine", runtime)
    monkeypatch.setattr(contract_processing, "create_execution_engine", runtime)
    monkeypatch.setattr(cycle, "create_execution_engine", runtime)

    async def verify(_settings, token):
        assert token == "synthetic"
        return AuthenticatedIdentity(manager.auth_user_id)

    monkeypatch.setattr(authentication, "verify_access_token", verify)
    class Storage:
        async def download(self, identity):
            return objects.get(identity)

        async def upload(self, identity, data):
            assert identity not in objects
            objects[identity] = data

    @asynccontextmanager
    async def storage(_settings):
        yield Storage()

    monkeypatch.setattr(document_processing, "open_document_storage", storage)
    monkeypatch.setattr(contract_processing, "open_document_storage", storage)

    class Operator:
        def transaction(self, *, force_rollback):
            assert force_rollback
            return nullcontext()

        def execute(self, statement, _params=None):
            if "storage.buckets" in statement:
                return SimpleNamespace(fetchone=lambda: ({"id": BUCKET, "public": False},))
            if "storage.objects" in statement:
                return SimpleNamespace(fetchall=lambda: [({"name": identity.key},)
                                                             for identity in sorted(objects, key=lambda item: item.key)])
            assert "READ ONLY" in statement

    operator = Operator()
    pdf = cycle.atlas_sow()
    parsed = parse_pdf(pdf)
    nonce = uuid4()
    fixture = cycle.Fixture(nonce, document_processing.upload_identity(manager, nonce, None, cycle.TITLE, pdf), pdf)
    source = TrustedSourceV1(fixture.upload.object.version_id, parsed, ManagerInputsV1(client_name="Atlas Logistics"))
    model = Mock()
    invoke = model.bind.return_value.invoke
    invoke.return_value = atlas_response(source)
    if resume_failed:
        invoke.side_effect = [RuntimeError("synthetic provider failure"), invoke.return_value]
    monkeypatch.setattr(workflow, "create_gemini_model", Mock(return_value=model))
    path = tmp_path / "state.json"
    receipt = {"keys": {key: str(uuid4()) for key in ("create", "correct", "stale", "confirm", "recovery")}}

    async def run():
        settings = Settings(_env_file=None, generation_provider="gemini")
        app = create_app(settings)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://in-process",
            headers={"Authorization": "Bearer synthetic"},
        ) as http:
            before = cycle._inventory(engine, operator)
            if resume_failed:
                with pytest.raises(cycle.ManagerError, match="expected HTTP 200, received HTTP 503"):
                    await cycle.exercise(http, "synthetic", engine, operator, manager, path, receipt, fixture, parsed, before)
                failed = cycle._inventory(engine, operator)
                assert failed["contracts"] == (1, 0, 3)
                receipt.update(json.loads(path.read_text(encoding="utf-8")))
                assert await cycle.resume(http, engine, operator, manager, path, receipt, parsed, failed)
                with pytest.raises(cycle.ManagerError, match="does not identify an available retry"):
                    await cycle.resume(http, engine, operator, manager, path, receipt, parsed, failed)
                assert receipt["retry_observation"]["sdk"]["invocations"] == 1
                assert cycle._inventory(engine, operator) == failed | {"contracts": (1, 2, 7)}
            else:
                assert await cycle.exercise(http, "synthetic", engine, operator, manager, path, receipt, fixture, parsed, before)
            assert await cycle.recover(http, settings, engine, operator, manager, path, receipt, parsed,
                                       cycle._inventory(engine, operator))
            completed = cycle._inventory(engine, operator)
            assert completed["contracts"] == (2, 2, 11 if resume_failed else 9)
            assert await cycle._inspect(http, completed, receipt)
            assert cycle._inventory(engine, operator) == completed

    asyncio.run(run())
    assert len(objects) == (3 if resume_failed else 1)
    assert invoke.call_count == (2 if resume_failed else 1)
    persisted = json.loads(path.read_text(encoding="utf-8"))
    assert persisted["pending"] is None
    assert persisted["e2e_state"] == ["ready", "planning", None]
    assert persisted["recovery_state"] == ["failed", "contract", "extraction_attempts_exhausted"]


def test_disposable_authenticated_contract_endpoints(contract_runtime, monkeypatch):
    import json
    from unittest.mock import Mock

    from langchain_core.exceptions import ModelTimeoutError
    from langchain_core.messages import AIMessage

    from app import contract_processing
    from app.contract_analysis import workflow
    from app.contract_analysis.schemas import ManagerInputsV1, TrustedSourceV1
    from backend.tests.contract_analysis_responses import span_candidate

    _, baseline_engine, (manager, other), (first, second), knowledge, parsed = contract_runtime
    def runtime(_settings):
        return create_engine(disposable_url(RUNTIME), poolclass=NullPool, hide_parameters=True)
    monkeypatch.setattr(runtime_db, "create_runtime_engine", runtime)
    monkeypatch.setattr(contract_processing, "create_execution_engine", runtime)

    plan = {"storage": "ok", "provider": "ok", "bearer_active": True}

    async def verify(_settings, token):
        actor = {"first": manager, "second": other}.get(token)
        if actor is None or (actor == manager and not plan["bearer_active"]):
            raise InvalidAccessToken("synthetic rejection")
        return AuthenticatedIdentity(actor.auth_user_id)
    monkeypatch.setattr(authentication, "verify_access_token", verify)
    pdf = synthetic_sows()[0]

    class Storage:
        async def download(self, identity):
            assert (identity.organization_id, identity.version_id) == (manager.organization_id, first["sow_version_id"])
            if plan["storage"] == "revoke":
                with connect_disposable(MIGRATOR) as db:
                    db.execute("UPDATE clientlaunch.profiles SET is_active=false WHERE id=%s", (manager.profile_id,))
            return b"%PDF-bad" if plan["storage"] == "wrong" else pdf

    @asynccontextmanager
    async def open_storage(_settings):
        yield Storage()
    monkeypatch.setattr(contract_processing, "open_document_storage", open_storage)

    def parse_source(data):
        if plan["storage"] == "parser":
            raise PdfParseError(PdfErrorCode.UNREADABLE_PDF)
        return parse_pdf(data)
    monkeypatch.setattr(contract_processing, "parse_pdf", parse_source)
    model = Mock()
    source = TrustedSourceV1(first["sow_version_id"], parsed, ManagerInputsV1(client_name="Acme Logistics"))

    def provider(_messages):
        with connect_disposable(ADMIN) as db:
            assert db.execute("SELECT a.state, a.xact_start IS NULL FROM pg_locks l "
                              "JOIN pg_stat_activity a USING (pid) WHERE l.locktype='advisory' AND l.objsubid=2 "
                              "AND l.granted AND a.datname=current_database()").fetchall() == [("idle", True)]
        if plan["provider"] == "timeout":
            raise ModelTimeoutError("private diagnostic")
        if plan["provider"] == "revoke_bearer":
            plan["bearer_active"] = False
        content = "malformed" if plan["provider"] == "malformed" else json.dumps(span_candidate(source, labelled_candidate(1)))
        return AIMessage(content=content, response_metadata={"finish_reason": "STOP"})
    model.bind.return_value.invoke.side_effect = provider
    monkeypatch.setattr(workflow, "create_gemini_model", Mock(return_value=model))

    base = "/api/v1/initiations"
    headers, other_headers = {"Authorization": "Bearer first"}, {"Authorization": "Bearer second"}
    payload = {name: str(first[name]) for name in ("client_id", "sow_version_id")}
    with TestClient(create_app(Settings(_env_file=None, generation_provider="gemini"))) as http:
        def create(body=None, key=None, status=201):
            response = http.post(base, headers=headers | {"Idempotency-Key": str(key or uuid4())}, json=body or payload)
            assert response.status_code == status, response.text
            assert response.headers["cache-control"] == "no-store"
            return response.json()

        key = uuid4()
        item = create(key=key)
        assert create(key=key, status=200)["id"] == item["id"]
        create(payload | {"requested_deadline": "2027-06-01"}, key=key, status=409)
        create(payload | {"client_id": str(second["client_id"])}, status=404)
        create(payload | {"sow_version_id": str(knowledge)}, status=404)
        path = base + "/" + item["id"]
        assert http.get(path, headers=other_headers).json() == {"detail": {"code": "not_found"}}
        assert http.get(base, headers=other_headers).json()["items"] == []
        with extraction_advance(baseline_engine, manager, UUID(item["id"])) as abandoned:
            assert http.get(path, headers=headers).json()["workflow_status"] == "running"
            active = http.post(path + "/retry", headers=headers, json={
                "expected_attempt": 1, "abandoned_advance_id": str(abandoned.advance_id),
            })
            assert active.status_code == 409 and active.json()["detail"]["code"] == "execution_busy"
            assert active.headers["location"] == path
        stale = http.post(path + "/retry", headers=headers, json={
            "expected_attempt": 1, "abandoned_advance_id": str(uuid4()),
        })
        assert stale.status_code == 409 and stale.json()["detail"]["code"] == "stale_execution_claim"
        recovered = http.post(path + "/retry", headers=headers, json={
            "expected_attempt": 1, "abandoned_advance_id": str(abandoned.advance_id),
        })
        assert recovered.status_code == 200, recovered.text
        state = recovered.json()
        assert (state["workflow_status"], state["stage"], state["pending_action"], state["advance_attempts"]) == (
            "waiting", "contract", "contract_review", 2,
        )
        revision_path = path + "/revisions/" + state["current_revision_id"]
        revision_response = http.get(revision_path, headers=headers)
        assert revision_response.status_code == 200 and revision_response.json()["evidence"]["sha256"] == parsed.sha256
        assert http.get(revision_path, headers=other_headers).status_code == 404
        assert http.post(path + "/retry", headers=headers, json={"expected_attempt": 1}).status_code == 409
        assert [kind for kind, _ in contract_audit_events(UUID(item["id"]))] == [
            "initiation_created", "extraction_claimed", "extraction_recovered", "extraction_completed",
        ]
        assert model.bind.return_value.invoke.call_count == 1

        for storage, provider_mode, code, status in (
            ("wrong", "ok", "source_integrity_failed", 409), ("ok", "timeout", "model_timeout", 504),
            ("ok", "malformed", "invalid_candidate", 422), ("parser", "ok", "unreadable_pdf", 422),
        ):
            plan.update(storage=storage, provider=provider_mode)
            failure_path = base + "/" + create()["id"]
            response = http.post(failure_path + "/start", headers=headers, json={"expected_attempt": 0})
            assert response.status_code == status and response.json() == {"detail": {"code": code}}
            failed = http.get(failure_path, headers=headers).json()
            assert failed["workflow_status"] == "failed" and failed["last_error_code"] == code
            assert failed["advance_id"] is None and failed["current_revision_id"] is None
            if storage == "wrong":
                assert http.post(failure_path + "/retry", headers=headers, json={"expected_attempt": 1}).status_code == 409
                exhausted = http.post(failure_path + "/retry", headers=headers, json={"expected_attempt": 2})
                assert exhausted.json() == {"detail": {"code": "extraction_attempts_exhausted"}}

        plan.update(storage="ok", provider="ok")
        with connect_disposable(MIGRATOR) as db:
            db.execute("UPDATE clientlaunch.clients SET name='Atlas Logistics' WHERE id=%s", (first["client_id"],))
        mismatch_path = base + "/" + create()["id"]
        response = http.post(mismatch_path + "/start", headers=headers, json={"expected_attempt": 0})
        assert response.status_code == 200, response.text
        assert response.json()["pending_action"] == "contract_review"
        mismatch = http.get(mismatch_path + "/revisions/" + response.json()["current_revision_id"], headers=headers)
        assert "client_identity_conflict" in {issue["code"] for issue in mismatch.json()["facts"]["contradictions"]}
        assert mismatch.json()["facts"]["gates"]["planning_blocked"] is True

        revoked_id = create()["id"]
        revoked_path = base + "/" + revoked_id
        plan["storage"] = "revoke"
        assert http.post(revoked_path + "/start", headers=headers, json={"expected_attempt": 0}).status_code == 403
        with connect_disposable(MIGRATOR) as db:
            db.execute("UPDATE clientlaunch.profiles SET is_active=true WHERE id=%s", (manager.profile_id,))
        still_running = http.get(revoked_path, headers=headers).json()
        assert still_running["workflow_status"] == "running" and still_running["current_revision_id"] is None
        assert model.bind.return_value.invoke.call_count == 4

        plan.update(storage="ok", provider="revoke_bearer")
        rejected = http.post(revoked_path + "/retry", headers=headers, json={
            "expected_attempt": 1, "abandoned_advance_id": still_running["advance_id"],
        })
        assert rejected.status_code == 401 and rejected.headers["cache-control"] == "no-store"
        plan["bearer_active"] = True
        after_rejection = http.get(revoked_path, headers=headers).json()
        assert after_rejection["workflow_status"] == "running" and after_rejection["current_revision_id"] is None
        assert after_rejection["advance_id"] != still_running["advance_id"]
        assert [kind for kind, _ in contract_audit_events(UUID(revoked_id))] == [
            "initiation_created", "extraction_claimed", "extraction_recovered",
        ]
        assert model.bind.return_value.invoke.call_count == 5


def verify_business_constraints():
    def check_defaults(row):
        record_id, created_at, *active = row
        assert isinstance(record_id, UUID) and record_id.version == 4
        assert created_at.utcoffset() is not None
        if active:
            assert active == [True]
        return record_id

    org_sql = "INSERT INTO clientlaunch.organizations (slug, name, time_zone) VALUES (%s, %s, 'UTC')"
    profile_sql = "INSERT INTO clientlaunch.profiles (organization_id, display_name, auth_user_id) VALUES (%s, %s, %s)"
    client_sql = "INSERT INTO clientlaunch.clients (organization_id, code, name) VALUES (%s, %s, 'Synthetic Client')"
    employee_sql = (
        "INSERT INTO clientlaunch.employees (organization_id, code, display_name, weekly_capacity_minutes) "
        "VALUES (%s, %s, 'Synthetic Employee', %s)"
    )
    skill_sql = "INSERT INTO clientlaunch.skills (organization_id, slug, name) VALUES (%s, 'data-modeling', 'Data Modeling')"
    membership_sql = "INSERT INTO clientlaunch.employee_skills (organization_id, employee_id, skill_id) VALUES (%s, %s, %s)"
    contact_sql = (
        "INSERT INTO clientlaunch.clients (organization_id, code, name, contact_name, contact_email, contact_verified_at) "
        "VALUES (%s, 'contact-only', 'Synthetic Client', %s, %s, %s)"
    )

    with connect_disposable(MIGRATOR) as migrator:
        def reject(error, statement, params):
            with pytest.raises(error), migrator.transaction():
                migrator.execute(statement, params)

        org_a = check_defaults(migrator.execute(
            org_sql + " RETURNING id, created_at, is_active", ("synthetic-a", "Synthetic A"),
        ).fetchone())
        org_b = check_defaults(migrator.execute(
            org_sql + " RETURNING id, created_at, is_active", ("synthetic-b", "Synthetic B"),
        ).fetchone())
        subject = uuid4()
        profile_insert = profile_sql + " RETURNING id, created_at, is_active, role, auth_user_id"
        for display_name, auth_subject in [("Manager", subject), ("Unlinked A", None), ("Unlinked B", None)]:
            profile = migrator.execute(profile_insert, (org_a, display_name, auth_subject)).fetchone()
            check_defaults(profile[:3])
            assert profile[3:] == ("manager", auth_subject)

        check_defaults(migrator.execute(
            client_sql + " RETURNING id, created_at, is_active", (org_a, "CLIENT-1"),
        ).fetchone())
        verified_at = migrator.execute("SELECT now()").fetchone()[0]
        contact = migrator.execute(
            contact_sql + " RETURNING id, created_at, is_active, contact_verified_at",
            (org_b, "Synthetic Contact", "contact@example.test", verified_at),
        ).fetchone()
        check_defaults(contact[:3])
        assert contact[3] == verified_at
        migrator.execute(client_sql, (org_b, "CLIENT-1"))

        employee_a = check_defaults(migrator.execute(
            employee_sql + " RETURNING id, created_at, is_active", (org_a, "EMP-1", 0),
        ).fetchone())
        employee_b = check_defaults(migrator.execute(
            employee_sql + " RETURNING id, created_at, is_active", (org_b, "EMP-1", 2400),
        ).fetchone())
        skill_a = check_defaults(migrator.execute(skill_sql + " RETURNING id, created_at", (org_a,)).fetchone())
        skill_b = check_defaults(migrator.execute(skill_sql + " RETURNING id, created_at", (org_b,)).fetchone())
        membership = (org_a, employee_a, skill_a)
        membership_created_at = migrator.execute(membership_sql + " RETURNING created_at", membership).fetchone()[0]
        assert membership_created_at.utcoffset() is not None
        migrator.execute(membership_sql, (org_b, employee_b, skill_b))

        for statement, params in [
            (org_sql, ("synthetic-a", "Duplicate")),
            (profile_sql, (org_b, "Duplicate subject", subject)),
            (client_sql, (org_a, "CLIENT-1")),
            (employee_sql, (org_a, "EMP-1", 100)),
            (skill_sql, (org_a,)),
            (membership_sql, membership),
        ]:
            reject(errors.UniqueViolation, statement, params)

        for capacity in (-1, 2401):
            reject(errors.CheckViolation, employee_sql, (org_a, "INVALID-CAPACITY", capacity))
        reject(errors.CheckViolation, org_sql, ("bad--slug", "Invalid"))
        reject(errors.CheckViolation, org_sql, ("blank-name", " \t "))
        reject(errors.CheckViolation,
               "INSERT INTO clientlaunch.profiles (organization_id, display_name, role) VALUES (%s, 'Manager', 'admin')",
               (org_a,))
        for name, email, verification in [
            ("Name only", None, None), (None, "contact@example.test", None), (None, None, verified_at),
            (" \t ", "contact@example.test", None), ("Contact", " \t ", None),
        ]:
            reject(errors.CheckViolation, contact_sql, (org_a, name, email, verification))

        for invalid_membership in [
            (org_a, employee_a, skill_b), (org_a, employee_b, skill_a),
            (org_a, uuid4(), skill_a), (org_a, employee_a, uuid4()),
        ]:
            reject(errors.ForeignKeyViolation, membership_sql, invalid_membership)
        for table, record_id in (("organizations", org_a), ("employees", employee_a), ("skills", skill_a)):
            reject((errors.ForeignKeyViolation, errors.RestrictViolation), sql.SQL("DELETE FROM {} WHERE id = %s").format(
                sql.Identifier(BUSINESS_SCHEMA, table),
            ), (record_id,))


def verify_business_permissions():
    non_select = "INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER, MAINTAIN, SELECT WITH GRANT OPTION"
    with connect_disposable(RUNTIME) as runtime:
        assert runtime.execute("SELECT session_user, current_user").fetchone() == (RUNTIME, RUNTIME)
        for table in BUSINESS_TABLES:
            qualified = f"{BUSINESS_SCHEMA}.{table}"
            runtime.execute(sql.SQL("SELECT * FROM {} LIMIT 1").format(sql.Identifier(BUSINESS_SCHEMA, table)))
            assert runtime.execute("SELECT has_table_privilege(%s, %s)", (qualified, non_select)).fetchone() == (False,)
        for statement in (
            "INSERT INTO clientlaunch.organizations (slug, name, time_zone) VALUES ('runtime', 'Runtime', 'UTC')",
            "UPDATE clientlaunch.organizations SET name = 'Runtime'",
            "DELETE FROM clientlaunch.organizations",
            "TRUNCATE clientlaunch.organizations",
            "CREATE TABLE clientlaunch.runtime_probe (id integer)",
            "ALTER TABLE clientlaunch.organizations ADD COLUMN runtime_probe integer",
            "DROP TABLE clientlaunch.organizations",
            "SELECT * FROM clientlaunch.alembic_version",
        ):
            with pytest.raises(errors.InsufficientPrivilege), runtime.transaction():
                runtime.execute(statement)

    with connect_disposable(ADMIN) as admin:
        for role in API_ROLES:
            assert admin.execute(
                "SELECT has_schema_privilege(%s, 'clientlaunch', 'USAGE, CREATE')", (role,),
            ).fetchone() == (False,)
            for table in (*BUSINESS_TABLES, "alembic_version"):
                assert admin.execute(
                    "SELECT has_table_privilege(%s, %s, %s)", (role, f"{BUSINESS_SCHEMA}.{table}", "SELECT, " + non_select),
                ).fetchone() == (False,)
