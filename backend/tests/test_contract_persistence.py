from importlib import import_module
from io import StringIO
from pathlib import Path
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.contract_analysis.schemas import ExtractionCandidateV1, ManagerInputsV1, TrustedSourceV1
from app.contract_analysis.validation import validate_candidate
from app.db.contract_execution import validated_snapshot
from app.db.contract_records import ContractError
from app.pdf_parser import parse_pdf
from backend.scripts.synthetic_sows import synthetic_sows
from backend.tests.contract_analysis_labels import labelled_candidate

PARENT = "c3f1a7e9d204"
REVISION = "d6e2b4a8f731"
REVIEW_REVISION = "9a4f71c2e605"


def test_contract_review_grants_only_the_two_required_columns(monkeypatch):
    def reject_connection(*_args, **_kwargs):
        pytest.fail("Offline migration opened a database connection")

    monkeypatch.setattr("psycopg.connect", reject_connection)
    output = StringIO()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=output)
    assert ScriptDirectory.from_config(config).get_revision(REVIEW_REVISION).down_revision == REVISION
    command.upgrade(config, f"{REVISION}:{REVIEW_REVISION}", sql=True)
    forward = output.getvalue()
    output.seek(0)
    output.truncate()
    command.downgrade(config, f"{REVIEW_REVISION}:{REVISION}", sql=True)
    backward = output.getvalue()
    permissions = {
        "INSERT (created_by) ON TABLE clientlaunch.contract_revisions",
        "UPDATE (stage) ON TABLE clientlaunch.initiations",
    }
    assert {line for line in forward.splitlines() if line.startswith("GRANT ")} == {
        f"GRANT {permission} TO clientlaunch_runtime;" for permission in permissions
    }
    assert {line for line in backward.splitlines() if line.startswith("REVOKE ")} == {
        f"REVOKE {permission} FROM clientlaunch_runtime;" for permission in permissions
    }
    for script in (forward, backward):
        statements = [line for line in script.splitlines() if line and not line.startswith("--")]
        assert len(statements) == 6
        assert statements[0] == "BEGIN;" and statements[-1] == "COMMIT;"
        assert statements[1] == "SET LOCAL search_path TO pg_catalog;"


INSERT = {
    "initiations": {"id", "organization_id", "client_id", "sow_version_id", "created_by",
                    "requested_start", "requested_deadline"},
    "contract_revisions": {"id", "organization_id", "initiation_id", "revision_no", "schema_version", "source",
                           "facts", "evidence"},
    "audit_events": {"organization_id", "initiation_id", "actor_kind", "actor_profile_id", "event_type",
                     "object_type", "object_id", "result", "details"},
}
UPDATE = {"workflow_status", "pending_action", "advance_attempts", "advance_id", "advance_started_at",
          "last_error_code", "updated_at"}


@pytest.fixture(scope="module", params=(1, 2))
def labelled_snapshot(request):
    number = request.param
    source = TrustedSourceV1(UUID(int=number), parse_pdf(synthetic_sows()[number - 1]),
                            ManagerInputsV1(client_name="Acme Logistics"))
    result = validate_candidate(source, ExtractionCandidateV1.model_validate(labelled_candidate(number)))
    return source, result


def test_durable_snapshot_matches_labelled_fixture(labelled_snapshot):
    source, result = labelled_snapshot
    assert validated_snapshot(source, result) == result


@pytest.mark.parametrize("fault", ("quotation", "wrong_hash", "missing_reference", "invalid_schema", "gates"))
def test_durable_snapshot_rejects_mutated_output(labelled_snapshot, fault):
    source, original = labelled_snapshot
    result = original.model_copy(deep=True)
    if fault == "quotation":
        span = result.evidence.spans[0]
        span.quotation = "X" * len(span.quotation)
    elif fault == "wrong_hash":
        result.evidence.sha256 = "e" * 64
    elif fault == "missing_reference":
        result.facts.facts[0].evidence_ids = ["E999"]
    elif fault == "invalid_schema":
        result.facts = {}
    else:
        result.facts.gates.approval_blocked = not result.facts.gates.approval_blocked
    with pytest.raises(ContractError, match="invalid_snapshot|source_snapshot_mismatch"):
        validated_snapshot(source, result)


def test_contract_write_permissions_offline(monkeypatch):
    def reject_connection(*_args, **_kwargs):
        pytest.fail("Offline migration opened a database connection")

    monkeypatch.setattr("psycopg.connect", reject_connection)
    output = StringIO()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=output)
    history = ScriptDirectory.from_config(config)
    assert history.get_revision(REVIEW_REVISION).down_revision == REVISION
    assert history.get_revision(REVISION).down_revision == PARENT
    migration = import_module("backend.migrations.versions.d6e2b4a8f731_grant_contract_persistence")
    assert migration.down_revision == PARENT
    command.upgrade(config, f"{PARENT}:{REVISION}", sql=True)
    expected = {
        "GRANT INSERT (id, organization_id, client_id, sow_version_id, created_by, requested_start, requested_deadline), "
        "UPDATE (workflow_status, pending_action, advance_attempts, advance_id, advance_started_at, last_error_code, "
        "updated_at) ON TABLE clientlaunch.initiations TO clientlaunch_runtime;",
        "GRANT INSERT (id, organization_id, initiation_id, revision_no, schema_version, source, facts, evidence) "
        "ON TABLE clientlaunch.contract_revisions TO clientlaunch_runtime;",
        "GRANT INSERT (organization_id, initiation_id, actor_kind, actor_profile_id, event_type, object_type, "
        "object_id, result, details) ON TABLE clientlaunch.audit_events TO clientlaunch_runtime;",
    }
    forward = [line for line in output.getvalue().splitlines() if line and not line.startswith("--")]
    assert forward[:2] == ["BEGIN;", "SET LOCAL search_path TO pg_catalog;"]
    assert set(forward[2:-2]) == expected
    assert forward[-2:] == [
        f"UPDATE clientlaunch.alembic_version SET version_num='{REVISION}' "
        f"WHERE clientlaunch.alembic_version.version_num = '{PARENT}';", "COMMIT;",
    ]
    output.seek(0)
    output.truncate(0)
    command.downgrade(config, f"{REVISION}:{PARENT}", sql=True)
    backward = [line for line in output.getvalue().splitlines() if line and not line.startswith("--")]
    assert backward[:2] == forward[:2]
    assert set(backward[2:-2]) == {line.replace("GRANT ", "REVOKE ").replace(" TO ", " FROM ") for line in expected}
    assert backward[-2:] == [
        f"UPDATE clientlaunch.alembic_version SET version_num='{PARENT}' "
        f"WHERE clientlaunch.alembic_version.version_num = '{REVISION}';", "COMMIT;",
    ]
