import os
from collections import Counter
from dataclasses import replace
from unittest.mock import MagicMock, Mock
from uuid import UUID

import pytest
from sqlalchemy import URL
from sqlalchemy.exc import OperationalError

from app.db.models import Employee, Organization
from app.integrations.database import DatabaseConfigurationError
from backend.scripts import seed_nexora
from backend.scripts.nexora_dataset import NEXORA, DatasetError, validate_dataset

TARGET = "abcdefghijklmnopqrst"
OTHER_TARGET = "tsrqponmlkjihgfedcba"
SECRET = "synthetic-seed-password"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def block_connection(*_args, **_kwargs):
        pytest.fail("Nexora unit tests must not create a database engine")

    monkeypatch.setattr(seed_nexora, "create_engine", block_connection)
    for name in tuple(os.environ):
        if name.upper().startswith("PG"):
            monkeypatch.delenv(name)


def test_manifest_matches_the_demo_contract():
    validate_dataset(NEXORA)
    assert (NEXORA.organization.slug, NEXORA.organization.name, NEXORA.organization.time_zone) == (
        "nexora-technologies", "Nexora Technologies", "Asia/Colombo",
    )
    assert len({employee.code for employee in NEXORA.employees}) == len(NEXORA.employees) == 20
    assert len({employee.name for employee in NEXORA.employees}) == 20
    assert len({client.code for client in NEXORA.clients}) == len(NEXORA.clients) == 5
    assert {client.name for client in NEXORA.clients} == {
        "Vertex Retail", "Meridian Finance", "NovaCare Health", "Atlas Logistics", "EduBridge Learning",
    }
    capacities = Counter(employee.weekly_minutes for employee in NEXORA.employees)
    assert capacities == {1200: 2, 1500: 2, 1800: 4, 2100: 4, 2400: 8}
    assert sum(employee.weekly_minutes for employee in NEXORA.employees) == 40200
    mappings = {(employee.code, slug) for employee in NEXORA.employees for slug in employee.skills}
    assert len(mappings) == 80
    assert len(set(NEXORA.skills)) == len(NEXORA.skills) == 25
    usage = Counter(slug for _, slug in mappings)
    assert set(usage) == dict(NEXORA.skills).keys()
    assert min(usage.values()) >= 2
    assert len({employee.skills for employee in NEXORA.employees}) == 20
    assert len({client.contact_email for client in NEXORA.clients}) == 5
    assert all(client.contact_email.endswith(".example.test") for client in NEXORA.clients)


def with_first_employee(**changes):
    return replace(NEXORA, employees=(replace(NEXORA.employees[0], **changes), *NEXORA.employees[1:]))


def with_first_client(**changes):
    return replace(NEXORA, clients=(replace(NEXORA.clients[0], **changes), *NEXORA.clients[1:]))


@pytest.mark.parametrize("dataset, message", [
    (replace(NEXORA, employees=NEXORA.employees[:-1]), "Expected 20 employees"),
    (replace(NEXORA, organization=replace(NEXORA.organization, name=" ")), "Organization requires"),
    (replace(NEXORA, organization=replace(NEXORA.organization, slug="another-company")), "Nexora slug"),
    (replace(NEXORA, organization=replace(NEXORA.organization, time_zone="Asia/Imaginary")), "IANA"),
    (replace(NEXORA, skills=(NEXORA.skills[1], *NEXORA.skills[1:])), "Duplicate skill slug"),
    (replace(NEXORA, skills=(("Bad_Slug", "Machine Learning"), *NEXORA.skills[1:])), "normalized slug"),
    (with_first_employee(code=NEXORA.employees[1].code), "Duplicate employee code"),
    (with_first_employee(name="\t"), "Employees require"),
    (with_first_employee(skills=("nonexistent-skill",)), "reference known skills"),
    (with_first_employee(skills=("python", "python")), "Duplicate employee-skill mapping"),
    (with_first_employee(skills=("python",)), "80 employee-skill mappings"),
    (with_first_employee(weekly_minutes=2401), "integer from 0 to 2400"),
    (with_first_employee(weekly_minutes=2400.0), "integer from 0 to 2400"),
    (with_first_employee(weekly_minutes=1200), "capacity distribution"),
    (with_first_employee(specialization="Consultant"), "specialization distribution"),
    (with_first_client(code=NEXORA.clients[1].code), "Duplicate client code"),
    (with_first_client(contact_name=" "), "Clients require"),
    (with_first_client(contact_email=None), "valid email"),
    (with_first_client(contact_email="contact@real-domain.invalid.example.com"), "valid email"),
    (with_first_client(contact_email="contact@example.test.real-domain.com"), "valid email"),
    (with_first_client(contact_email="contact@-invalid.example.test"), "valid email"),
    (with_first_client(contact_email="invalid..local@example.test"), "valid email"),
    (with_first_client(contact_email="Contact <contact@example.test>"), "valid email"),
])
def test_manifest_rejects_malformed_data_before_a_connection(dataset, message):
    with pytest.raises(DatasetError, match=message):
        seed_nexora.run_seed(URL.create("postgresql+psycopg"), dataset, apply=True)


@pytest.fixture
def development_env(tmp_path, monkeypatch):
    ca = tmp_path / "trusted-ca.crt"
    ca.touch()
    url = URL.create(
        "postgresql+psycopg", username=f"clientlaunch_migrator.{TARGET}", password=SECRET,
        host="synthetic.pooler.supabase.com", database="postgres", port=5432,
        query={"sslmode": "verify-full", "sslrootcert": str(ca)},
    )
    env = tmp_path / ".env"
    monkeypatch.setattr(seed_nexora, "ROOT_ENV", env)

    def write(url: URL = url, target: str = TARGET):
        env.write_text(
            f"CLIENTLAUNCH_SUPABASE_URL=https://{target}.supabase.co\n"
            f"CLIENTLAUNCH_MIGRATION_DATABASE_URL='{url.render_as_string(hide_password=False)}'\n",
            encoding="utf-8",
        )

    write()
    return url, write


def test_dry_run_is_offline_by_default(monkeypatch, capsys):
    def unexpected_target(*_args):
        pytest.fail("Offline validation must not read connection settings")

    monkeypatch.setattr(seed_nexora, "development_url", unexpected_target)
    assert seed_nexora.main([]) == 0
    output = capsys.readouterr().out
    assert "No database connection opened" in output
    assert "organizations=1 clients=5 employees=20 skills=25 employee_skills=80" in output


@pytest.mark.parametrize("flags", [[], ["--apply"]])
def test_database_preview_or_explicit_write(development_env, monkeypatch, capsys, flags):
    url, _ = development_env
    plans = (seed_nexora.TablePlan(Organization.__table__, missing=[{"slug": NEXORA.organization.slug}]),)
    run = Mock(return_value=plans)
    monkeypatch.setattr(seed_nexora, "run_seed", run)
    assert seed_nexora.main(["--target", TARGET, *flags]) == 0
    run.assert_called_once_with(url, NEXORA, apply=bool(flags))
    assert f"inserted={int(bool(flags))} existing=0 conflicting=0" in capsys.readouterr().out


@pytest.mark.parametrize("args", [["--apply"], ["--apply", "--target"], ["--apply=true"], ["--application"]])
def test_write_requires_both_explicit_flags(monkeypatch, args):
    monkeypatch.setattr(seed_nexora, "development_url", Mock(side_effect=AssertionError("Unexpected target lookup")))
    assert seed_nexora.main(args) == 1


def test_target_requires_local_origin_and_migration_login_to_match(development_env, monkeypatch):
    url, write = development_env
    monkeypatch.setenv("CLIENTLAUNCH_SUPABASE_URL", f"https://{OTHER_TARGET}.supabase.co")
    monkeypatch.setenv("CLIENTLAUNCH_MIGRATION_DATABASE_URL", "invalid-inherited-connection")
    assert seed_nexora.development_url(TARGET) == url
    with pytest.raises(seed_nexora.SeedError, match="project URL does not match"):
        seed_nexora.development_url(OTHER_TARGET)
    write(url.set(username=f"clientlaunch_migrator.{OTHER_TARGET}"))
    with pytest.raises(DatabaseConfigurationError, match="does not match"):
        seed_nexora.development_url(TARGET)
    write(url.set(username=f"clientlaunch_runtime.{TARGET}"))
    with pytest.raises(DatabaseConfigurationError, match="assigned shared session-pooler login"):
        seed_nexora.development_url(TARGET)


def test_target_requires_trusted_tls_and_rejects_libpq_overrides(development_env, monkeypatch):
    url, write = development_env
    write(url.update_query_dict({"sslmode": "require"}))
    with pytest.raises(DatabaseConfigurationError, match="verify-full"):
        seed_nexora.development_url(TARGET)
    write()
    monkeypatch.setenv("PGHOSTADDR", "127.0.0.1")
    with pytest.raises(seed_nexora.SeedError, match="PG-prefixed"):
        seed_nexora.development_url(TARGET)


def test_credential_redaction_for_arguments_and_database_errors(development_env, monkeypatch, capsys):
    assert seed_nexora.main(["--target", SECRET]) == 1
    assert seed_nexora.main([SECRET]) == 1
    run = Mock(side_effect=OperationalError(None, None, RuntimeError(f"DSN contains {SECRET}")))
    monkeypatch.setattr(seed_nexora, "run_seed", run)
    assert seed_nexora.main(["--target", TARGET, "--apply"]) == 1
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert "Seed failed" in captured.out


@pytest.mark.parametrize("identity, versions, error", [
    (("not-the-target", "clientlaunch_migrator", "clientlaunch_migrator", "clientlaunch_migrator"),
     ["1b73a4e2c9d6"], "ownership did not match"),
    (("postgres", "clientlaunch_migrator", "clientlaunch_runtime", "clientlaunch_migrator"),
     ["1b73a4e2c9d6"], "ownership did not match"),
    (("postgres", "clientlaunch_migrator", "clientlaunch_migrator", "different_owner"),
     ["1b73a4e2c9d6"], "ownership did not match"),
    *[
        (("postgres", "clientlaunch_migrator", "clientlaunch_migrator", "clientlaunch_migrator"),
         versions, "exactly one reviewed compatible database revision")
        for versions in ([], ["unknown"], ["1b73a4e2c9d6", "a6f4c8e2b9d1"])
    ],
])
def test_database_identity_and_revision_are_checked_before_seeding(monkeypatch, identity, versions, error):
    engine = MagicMock()
    connection = engine.begin.return_value.__enter__.return_value
    connection.execute.return_value.one.return_value = identity
    connection.exec_driver_sql.return_value.scalars.return_value.all.return_value = versions
    monkeypatch.setattr(seed_nexora, "create_engine", Mock(return_value=engine))
    monkeypatch.setattr(seed_nexora, "verify_tls", Mock())
    plan = Mock(side_effect=AssertionError("Unexpected seed plan"))
    monkeypatch.setattr(seed_nexora, "plan_seed", plan)
    with pytest.raises(seed_nexora.SeedError, match=error):
        seed_nexora.run_seed(URL.create("postgresql+psycopg", database="postgres"), NEXORA, apply=False)
    assert connection.exec_driver_sql.call_args_list[0].args == (
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY",
    )
    engine.dispose.assert_called_once()
    plan.assert_not_called()


@pytest.mark.parametrize("source", ["natural-key", "stable-id", "changed-values"])
def test_plan_reports_entity_collisions_without_exposing_existing_values(source):
    table = Employee.__table__
    org = UUID(int=1)
    expected = {"id": UUID(int=2), "organization_id": org, "code": "EMP-001", "display_name": "Fictional Name"}
    changes = {
        "natural-key": {"id": UUID(int=3)},
        "stable-id": {"organization_id": UUID(int=4), "code": "OTHER-KEY"},
        "changed-values": {"display_name": SECRET},
    }
    connection = Mock()
    connection.execute.return_value.mappings.return_value = [{**expected, **changes[source]}]
    plan = seed_nexora.plan_entities(connection, table, "code", [expected])
    assert (plan.existing, plan.missing, plan.conflicts) == (0, [], ["EMP-001"])


def test_membership_plan_detects_extra_links_and_keeps_conflict_details_synthetic():
    organization_id = UUID(int=1)
    employee_id = UUID(int=2)
    expected_skill = UUID(int=3)
    extra_skill = UUID(int=4)
    connection = Mock()
    connection.execute.return_value = [(employee_id, expected_skill), (employee_id, extra_skill)]
    plan = seed_nexora.plan_memberships(
        connection, organization_id, {employee_id: "EMP-001"}, {(employee_id, expected_skill)},
    )
    assert (plan.existing, plan.missing, plan.conflicts) == (1, [], ["EMP-001 (unexpected skill mapping)"])


@pytest.mark.parametrize("apply, conflict, insert", [(False, False, False), (True, True, False), (True, False, True)])
@pytest.mark.parametrize("revision", ["1b73a4e2c9d6", "a6f4c8e2b9d1", "e4b7d9a2c6f0", "c3f1a7e9d204", "d6e2b4a8f731"])
def test_missing_rows_are_inserted_only_on_conflict_free_apply(monkeypatch, apply, conflict, insert, revision):
    engine = MagicMock()
    connection = engine.begin.return_value.__enter__.return_value
    identity = ("postgres", "clientlaunch_migrator", "clientlaunch_migrator", "clientlaunch_migrator")
    connection.execute.return_value.one.return_value = identity
    connection.exec_driver_sql.return_value.scalars.return_value.all.return_value = [revision]
    monkeypatch.setattr(seed_nexora, "create_engine", Mock(return_value=engine))
    monkeypatch.setattr(seed_nexora, "verify_tls", Mock())
    organization = seed_nexora.TablePlan(Organization.__table__, missing=[{"slug": NEXORA.organization.slug}])
    employee = seed_nexora.TablePlan(Employee.__table__, conflicts=["EMP-001"] if conflict else [])
    plan_seed = Mock(return_value=(organization, employee))
    monkeypatch.setattr(seed_nexora, "plan_seed", plan_seed)

    assert seed_nexora.run_seed(URL.create("postgresql+psycopg", database="postgres"), NEXORA, apply=apply) == (
        organization, employee,
    )
    assert connection.execute.call_count == 1 + int(insert)
    statements = [call.args[0] for call in connection.exec_driver_sql.call_args_list]
    assert any(statement.startswith("LOCK TABLE ") for statement in statements) == apply
    if insert:
        statement, values = connection.execute.call_args.args
        assert statement.is_insert and statement.table == organization.table
        assert values == organization.missing
