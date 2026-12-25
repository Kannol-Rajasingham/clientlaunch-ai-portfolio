"""Opt-in Atlas verification through real FastAPI routes and the durable runner."""

import argparse
import asyncio
import json
import logging
import os
import sys
from contextlib import contextmanager
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4, uuid5

import httpx
from pydantic import SecretStr

from app.api.auth import ManagerProfile
from app.api.initiations import InitiationDetail, RevisionResponse
from app.contract_analysis.review import validate_review_snapshot
from app.contract_analysis.schemas import AnalysisSuccess, ManagerDateEvidence, ManagerInputsV1, SowEvidence, TrustedSourceV1
from app.contract_analysis.workflow import ModelCallMetrics, observe_model_call
from app.db.authorization import ManagerContext
from app.db.contract_execution import SAFE_FAILURES, create_execution_engine
from app.document_processing import upload_identity
from app.integrations.database import business_database_url
from app.integrations.document_storage import BUCKET, ObjectIdentity
from app.integrations.gemini import require_gemini_api_key
from app.integrations.supabase import supabase_api_key
from app.pdf_parser import parse_pdf
from backend.scripts import database_bootstrap as bootstrap
from backend.scripts.atlas_evaluation import (
    CLIENT, CLIENT_CODE, COMMENCEMENT, FACTS, FACT_ADDITIONS, evaluate_atlas, evaluation_summary,
)
from backend.scripts.contract_analysis_evaluation import verify_evidence
from backend.scripts.document_upload_inspection import operator_parameters, require
from backend.scripts.nexora_dataset import NEXORA
from backend.scripts.provision_manager import ManagerError, target_config
from backend.scripts.synthetic_sows import atlas_sow
from backend.scripts.verify_business import NEXORA_ID
from backend.scripts.verify_contract_pooler import TARGET
from backend.scripts.verify_contract_recovery import verify_durable_recovery
from backend.scripts.verify_document_upload import TITLE as ACME_TITLE
from backend.scripts.verify_document_upload import Fixture, checked_version, post, response_body
from backend.scripts.verify_manager import ME_PATH, prompt_login, sign_in, timed_get, verified_runtime_settings, verify_response

REPO = Path(__file__).resolve().parents[2]
TITLE = "[Synthetic M3] Atlas Logistics dock staffing pilot"
REVISION = "9a4f71c2e605"
CLIENT_ID = uuid5(NEXORA_ID, f"clients/{CLIENT_CODE}")
INITIATIONS = "/api/v1/initiations"
DOCUMENTS = "/api/v1/documents"


def _stamp(path: Path, receipt: dict, **changes) -> None:
    receipt.update(changes)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    temp.replace(path)


@contextmanager
def _read(engine):
    with engine.begin() as db:
        db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        db.exec_driver_sql("SET LOCAL statement_timeout TO '5s'")
        yield db


def _inventory(engine, operator) -> dict:
    with _read(engine) as db:
        app = dict(db.exec_driver_sql("""
            SELECT 'documents', coalesce(jsonb_agg(to_jsonb(d) ORDER BY id),'[]') FROM clientlaunch.documents d
            UNION ALL SELECT 'versions', coalesce(jsonb_agg(to_jsonb(v) ORDER BY id),'[]') FROM clientlaunch.document_versions v
        """).all())
        app["contracts"] = tuple(db.exec_driver_sql("""
            SELECT (SELECT count(*) FROM clientlaunch.initiations),
                   (SELECT count(*) FROM clientlaunch.contract_revisions),
                   (SELECT count(*) FROM clientlaunch.audit_events)
        """).one())
    with operator.transaction(force_rollback=True):
        operator.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        bucket = operator.execute("SELECT to_jsonb(b) FROM storage.buckets b WHERE id=%s AND NOT public", (BUCKET,)).fetchone()
        require(bucket is not None, "The expected private document bucket is unavailable.")
        app["bucket"] = bucket[0]
        app["objects"] = [row[0] for row in operator.execute(
            "SELECT to_jsonb(o) FROM storage.objects o WHERE bucket_id=%s ORDER BY name LIMIT 4", (BUCKET,),
        ).fetchall()]
    return app


def _fingerprint(inventory: dict) -> str:
    return sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest()


def _verify_upload(before: dict, after: dict, fixture: Fixture, manager: ManagerContext) -> None:
    for table, key, identifier in (
        ("documents", "id", str(fixture.upload.object.document_id)),
        ("versions", "id", str(fixture.upload.object.version_id)),
        ("objects", "name", fixture.upload.object.key),
    ):
        new = [row for row in after[table] if row[key] == identifier]
        require(len(new) == 1 and [row for row in after[table] if row[key] != identifier] == before[table],
                "The hosted upload inventory differs from the one-document budget.")
        row = new[0]
        if table == "documents":
            require((row["title"], row["kind"], row["organization_id"], row["created_by"]) ==
                    (TITLE, "sow", str(manager.organization_id), str(manager.profile_id)), "Document scope differs.")
        if table == "versions":
            require((row["document_id"], row["bucket"], row["object_key"], row["sha256"], row["status"]) ==
                    (str(fixture.upload.object.document_id), BUCKET, fixture.upload.object.key,
                     fixture.upload.sha256, "parsed"), "Stored source identity or checksum differs.")
    require(after["bucket"] == before["bucket"], "The private bucket configuration changed.")


def _verify_persisted(engine, manager, identity, status, attempts, advance_id, error, events, revisions=(),
                      *, stage="contract", action=None) -> None:
    with _read(engine) as db:
        scope = (manager.organization_id, UUID(str(identity)))
        row = db.exec_driver_sql("""
            SELECT workflow_status, stage, pending_action, advance_attempts, advance_id, last_error_code
            FROM clientlaunch.initiations WHERE organization_id=%s AND id=%s
        """, scope).one()
        records = db.exec_driver_sql("""
            SELECT id, source, created_by FROM clientlaunch.contract_revisions
            WHERE organization_id=%s AND initiation_id=%s ORDER BY revision_no
        """, scope).all()
        history = db.exec_driver_sql("""
            SELECT event_type, actor_kind, actor_profile_id, object_type, object_id, result, details
            FROM clientlaunch.audit_events WHERE organization_id=%s AND initiation_id=%s
            ORDER BY created_at,id
        """, scope).all()
    require(tuple(row) == (status, stage, action, attempts, advance_id, error) and tuple(records) == revisions,
            "Persisted workflow or immutable revision inventory differs.")
    require(len(history) == len(events), "Unexpected number of scoped audit events.")
    for event, expected in zip(history, events, strict=True):
        name, details, *reference = expected
        target = reference[0] if reference else scope[1]
        require(event[:6] == (name, "manager", manager.profile_id, "contract_revision" if reference else "initiation",
                             target, "failed" if "error_code" in details else "success")
                and all(event[6].get(key) == value for key, value in details.items()), "Scoped audit entry differs.")


async def _request(http, method, path, expected, *, body=None, key=None, timeout=25):
    headers = {"Idempotency-Key": key} if key else {}
    async with asyncio.timeout(timeout):
        response = await http.request(method, path, json=body, headers=headers)
    return response_body(response, expected, f"{method} {path.split('/')[-1] if path.endswith(('/start', '/review')) else 'resource'}")


async def _revision(http, path, identity) -> RevisionResponse:
    async with asyncio.timeout(25):
        response = await http.get(f"{path}/revisions/{identity}")
    response_body(response, 200, "Exact revision")
    return RevisionResponse.model_validate_json(response.content)


def _correction(facts, evaluation) -> dict:
    correction = {"manager_dates": {"commencement": COMMENCEMENT.isoformat()}}
    missing = {item.field for item in evaluation.missing}
    sections = {section.kind: section.state for section in facts.sections}
    edits = []
    for label in FACTS:
        if label.key in FACT_ADDITIONS and label.key in missing and sections.get(label.kind) == "missing":
            clause = FACT_ADDITIONS[label.key]
            edits.append({"kind": label.kind, "value": clause, "quotation": {"page": 1, "text": clause},
                          "modality": "required" if label.key == "scope" else "unspecified"})
    if edits:
        correction["facts"] = edits
    return correction


async def exercise(http, token, engine, operator, manager, receipt_path, receipt, fixture, parsed, before):
    source_identity = fixture.upload.object
    _stamp(receipt_path, receipt, pending="upload atlas version", document_id=str(source_identity.document_id),
           version_id=str(source_identity.version_id), sha256=parsed.sha256)
    upload = await post(http, DOCUMENTS, token, fixture, initial=True, key=str(fixture.nonce), title=TITLE)
    version = checked_version(upload, fixture, 1)
    detail = await _request(http, "GET", f"{DOCUMENTS}/{source_identity.document_id}", 200)
    require(detail["versions"] == [version.model_dump(mode="json")], "Scoped document read differs from the upload.")
    after_upload = _inventory(engine, operator)
    _verify_upload(before, after_upload, fixture, manager)
    require(after_upload["contracts"] == (0, 0, 0), "Contract tables changed before initiation.")
    _stamp(receipt_path, receipt, pending="create initiation")
    payload = {"client_id": str(CLIENT_ID), "sow_version_id": str(version.id)}
    run_key = receipt["keys"]["create"]
    created = await _request(http, "POST", INITIATIONS, 201, body=payload, key=run_key)
    path = f"{INITIATIONS}/{created['id']}"
    _stamp(receipt_path, receipt, initiation_id=created["id"])
    require(created == await _request(http, "POST", INITIATIONS, 200, body=payload, key=run_key)
            and (created["client_id"], created["sow_version_id"], created["workflow_status"]) ==
            (str(CLIENT_ID), str(version.id), "draft"), "Initiation binding or exact replay differs.")
    missing = await _request(http, "GET", f"{INITIATIONS}/{uuid4()}", 404)
    require(missing == {"detail": {"code": "not_found"}}, "Missing-resource response differs.")

    _stamp(receipt_path, receipt, pending="single extraction start", start_sent=True)
    advanced = InitiationDetail.model_validate(await _request(
        http, "POST", path + "/start", 200, body={"expected_attempt": 0}, timeout=160,
    ))
    return await _finish_review(http, engine, operator, manager, receipt_path, receipt, parsed, after_upload, advanced, 1)


async def _finish_review(http, engine, operator, manager, receipt_path, receipt, parsed, before, advanced, attempts):
    path = f"{INITIATIONS}/{receipt['initiation_id']}"
    version_id = UUID(receipt["version_id"])
    require((advanced.id, advanced.client_id, advanced.sow_version_id) ==
            (UUID(receipt["initiation_id"]), CLIENT_ID, version_id), "Extraction response differs from the retained initiation.")
    require((advanced.workflow_status, advanced.stage, advanced.pending_action, advanced.advance_attempts,
             advanced.advance_id) == ("waiting", "contract", "contract_review", attempts, None)
            and advanced.current_revision_id is not None, "Extraction did not reach mandatory exact-revision review.")
    initial = await _revision(http, path, advanced.current_revision_id)
    require((initial.id, initial.revision_no) == (advanced.current_revision_id, 1), "Extraction revision differs.")
    source = TrustedSourceV1(version_id, parsed, ManagerInputsV1(client_name=CLIENT))
    require(verify_evidence(source, initial.facts, initial.evidence), "Atlas extraction evidence or checksum differs.")
    evaluation = evaluate_atlas(initial.facts)
    summary = evaluation_summary(evaluation)
    _stamp(receipt_path, receipt, initial_revision_id=str(initial.id), extraction_evaluation=summary,
           pending="validate manager correction")
    print(json.dumps({"extraction": summary}), flush=True)

    correction = _correction(initial.facts, evaluation)
    corrected = await _request(http, "POST", path + "/revisions", 201, key=receipt["keys"]["correct"], timeout=55,
                               body={"expected_revision_id": str(initial.id), "correction": correction})
    current = await _revision(http, path, corrected["revision_id"])
    require((corrected["workflow_status"], corrected["stage"], corrected["pending_action"], current.revision_no) ==
            ("waiting", "contract", "contract_review", 2), "Corrected revision did not await confirmation.")
    validate_review_snapshot(source, AnalysisSuccess(facts=current.facts, evidence=current.evidence))
    manager_evidence = [span for span in current.evidence.spans if isinstance(span, ManagerDateEvidence)]
    require(len(manager_evidence) == 1 and
            (manager_evidence[0].revision_id, manager_evidence[0].recorded_by, manager_evidence[0].field,
             manager_evidence[0].quotation) == (current.id, manager.profile_id, "commencement", COMMENCEMENT.isoformat()),
            "Manager commencement provenance differs.")
    spans = lambda snapshot: {(s.page, s.start, s.end, s.quotation) for s in snapshot.evidence.spans if isinstance(s, SowEvidence)}
    require(spans(initial) <= spans(current) and await _revision(http, path, initial.id) == initial,
            "Original citations or immutable extraction revision changed.")
    corrected_summary = evaluation_summary(evaluate_atlas(current.facts, corrected=True))
    _stamp(receipt_path, receipt, corrected_revision_id=str(current.id), corrected_evaluation=corrected_summary,
           pending="confirm exact current revision")
    print(json.dumps({"corrected": corrected_summary}), flush=True)

    stale = await _request(http, "POST", path + "/review", 409, key=receipt["keys"]["stale"],
                           body={"expected_revision_id": str(initial.id), "confirm": True})
    require(stale == {"detail": {"code": "revision_changed"}}, "Stale confirmation was not rejected.")
    require(await _request(http, "GET", path + f"/revisions/{uuid4()}", 404) == {"detail": {"code": "not_found"}},
            "Missing revision verification response differs.")
    quality_passed = (corrected_summary["matched"] == corrected_summary["expected"]
                      and not corrected_summary["unexpected_count"])
    require(quality_passed or current.facts.gates.planning_blocked,
            "Atlas evaluation still has differences. Preserve the current revision for manager review before release.")
    confirmed = await _request(http, "POST", path + "/review", 200, key=receipt["keys"]["confirm"], timeout=55,
                               body={"expected_revision_id": str(current.id), "confirm": True})
    state = ("waiting", "clarification", "clarification") if current.facts.gates.planning_blocked else ("ready", "planning", None)
    require((confirmed["workflow_status"], confirmed["stage"], confirmed["pending_action"]) == state
            and confirmed["revision_id"] == str(current.id), "Exact revision confirmation did not respect the planning gate.")
    events = (("initiation_created", {}),)
    if attempts == 2:
        events += (("extraction_claimed", {"attempt": 1}),
                   ("extraction_failed", {"attempt": 1, "error_code": "model_unavailable"}))
    events += (
        ("extraction_claimed", {"attempt": attempts}), ("extraction_completed", {"attempt": attempts}, initial.id),
        ("contract_corrected", {"request_key": receipt["keys"]["correct"], "stage": "contract"}, current.id),
        ("contract_confirmed", {"request_key": receipt["keys"]["confirm"], "stage": state[1]}, current.id),
    )
    _verify_persisted(engine, manager, advanced.id, state[0], attempts, None, None, events,
                      ((initial.id, "extraction", None), (current.id, "manager_edit", manager.profile_id)),
                      stage=state[1], action=state[2])
    final = _inventory(engine, operator)
    require(final == before | {"contracts": (1, 2, len(events))}, "Hosted end-to-end inventory differs from the budget.")
    _stamp(receipt_path, receipt, pending=None, e2e_state=state, e2e_attempts=attempts, e2e_inventory=_fingerprint(final))
    return (state[1] == "planning" and summary["matched"] == summary["expected"]
            and not summary["unexpected_count"] and quality_passed)


def _resume_source(manager, receipt, parsed, before) -> None:
    require(tuple(len(before[key]) for key in ("documents", "versions", "objects")) == (2, 3, 3)
            and before["contracts"] == (1, 0, 3), "Hosted inventory differs from the failed Atlas attempt.")
    obj = ObjectIdentity(manager.organization_id, UUID(receipt["document_id"]), UUID(receipt["version_id"]))
    [document] = [row for row in before["documents"] if row["id"] == str(obj.document_id)]
    [version] = [row for row in before["versions"] if row["id"] == str(obj.version_id)]
    require((document["organization_id"], document["created_by"], document["title"], document["kind"],
             document["archived_at"]) == (str(manager.organization_id), str(manager.profile_id), TITLE, "sow", None),
            "The retained Atlas document or manager differs.")
    require((version["organization_id"], version["document_id"], version["status"], version["bucket"],
             version["object_key"], version["sha256"], version["byte_size"], version["page_count"]) ==
            (str(manager.organization_id), str(obj.document_id), "parsed", BUCKET, obj.key,
             parsed.sha256, parsed.byte_length, parsed.page_count)
            and parsed.sha256 == receipt.get("sha256") and any(row["name"] == obj.key for row in before["objects"]),
            "The retained Atlas version, checksum or private object differs.")


def _require_resume_receipt(receipt, identity: UUID) -> None:
    require(receipt.get("initiation_id") == str(identity) and receipt.get("start_sent") is True
            and receipt.get("pending") == "single extraction start" and not receipt.get("retry_sent"),
            "The local receipt does not identify an available retry for the requested initiation.")


async def resume(http, engine, operator, manager, receipt_path, receipt, parsed, before):
    identity = UUID(receipt["initiation_id"])
    _require_resume_receipt(receipt, identity)
    _resume_source(manager, receipt, parsed, before)
    path = f"{INITIATIONS}/{identity}"
    status = InitiationDetail.model_validate(await _request(http, "GET", path, 200))
    require((status.id, status.client_id, status.sow_version_id, status.current_revision_id,
             status.requested_start, status.requested_deadline) ==
            (identity, CLIENT_ID, UUID(receipt["version_id"]), None, None, None),
            "The retained Atlas initiation is not pinned to the expected source.")
    _verify_persisted(engine, manager, identity, "failed", 1, None, "model_unavailable", (
        ("initiation_created", {}), ("extraction_claimed", {"attempt": 1}),
        ("extraction_failed", {"attempt": 1, "error_code": "model_unavailable"}),
    ))
    metrics = ModelCallMetrics()
    result = {"http_status": None, "failure_code": None}
    _stamp(receipt_path, receipt, pending="single extraction retry", retry_sent=True)
    try:
        with observe_model_call(metrics):
            async with asyncio.timeout(160):
                response = await http.post(path + "/retry", json={"expected_attempt": 1})
        result["http_status"] = response.status_code
        if response.status_code != 200:
            body = response.json()
            detail = body.get("detail") if isinstance(body, dict) else None
            code = detail.get("code") if isinstance(detail, dict) else None
            if isinstance(code, str) and code in SAFE_FAILURES:
                result["failure_code"] = code
        advanced = InitiationDetail.model_validate(response_body(response, 200, "Atlas retry"))
    finally:
        summary = {**result, "sdk": asdict(metrics)}
        _stamp(receipt_path, receipt, retry_observation=summary)
        print(json.dumps({"retry_observation": summary}), flush=True)
    return await _finish_review(http, engine, operator, manager, receipt_path, receipt, parsed, before, advanced, 2)


async def recover(http, settings, engine, operator, manager, receipt_path, receipt, parsed, before):
    attempts = receipt.get("e2e_attempts", 1)
    require(type(attempts) is int and attempts in (1, 2), "The recorded Atlas attempt inventory differs.")
    audits = 5 + 2 * (attempts - 1)
    require(receipt.get("e2e_inventory") == _fingerprint(before) and before["contracts"] == (1, 2, audits),
            "Recovery needs the exact completed Atlas route inventory.")
    version_id = UUID(receipt["version_id"])
    prior = await _revision(http, f"{INITIATIONS}/{receipt['initiation_id']}", UUID(receipt["initial_revision_id"]))
    source = TrustedSourceV1(version_id, parsed, ManagerInputsV1(client_name=CLIENT))
    require(verify_evidence(source, prior.facts, prior.evidence), "The retained extraction source differs.")
    _stamp(receipt_path, receipt, pending="create recovery initiation", recovery_started=True)
    created = await _request(http, "POST", INITIATIONS, 201, key=receipt["keys"]["recovery"],
                             body={"client_id": str(CLIENT_ID), "sow_version_id": str(version_id)})
    identity = UUID(created["id"])
    _stamp(receipt_path, receipt, recovery_id=str(identity))
    runner = create_execution_engine(settings)
    try:
        verify_durable_recovery(
            runner, engine, manager, identity, parsed, AnalysisSuccess(facts=prior.facts, evidence=prior.evidence),
            lambda status, attempts, live, error, events: _verify_persisted(
                engine, manager, identity, status, attempts, live, error, events,
            ),
            lambda stage: _stamp(receipt_path, receipt, pending=stage),
        )
    finally:
        runner.dispose()
    require(_inventory(engine, operator) == before | {"contracts": (2, 2, audits + 4)},
            "Hosted recovery inventory differs from the budget.")
    _stamp(receipt_path, receipt, pending=None, recovery_state=["failed", "contract", "extraction_attempts_exhausted"])
    return True


def _check_hosted_revision(params) -> None:
    with bootstrap.connect(params) as db, db.transaction(force_rollback=True):
        db.execute("SET TRANSACTION READ ONLY")
        bootstrap.verify_session(db, params, bootstrap.MIGRATOR)
        require(db.execute("SELECT version_num FROM clientlaunch.alembic_version").fetchall() == [(REVISION,)],
                "The sole hosted revision must be the verified manager review revision.")


async def _inspect(http, before, receipt):
    states = []
    listing = await _request(http, "GET", INITIATIONS + "?limit=10", 200)
    for row in listing["items"]:
        if row["sow_version_id"] != receipt.get("version_id"):
            continue
        status = await _request(http, "GET", f"{INITIATIONS}/{row['id']}", 200)
        states.append({key: status[key] for key in (
            "id", "workflow_status", "stage", "pending_action", "advance_attempts", "advance_id",
            "last_error_code", "current_revision_id",
        )})
    print(json.dumps({
        "document_counts": [len(before[key]) for key in ("documents", "versions", "objects")],
        "contract_counts": before["contracts"], "last_pending_phase": receipt.get("pending"), "scoped_states": states,
    }))
    return True


async def _run(target, phase, receipt_path, receipt):
    from app.main import create_app

    original = bootstrap.private_env()
    config = target_config(target)
    uses_model = phase in {"e2e", "resume"}
    settings = verified_runtime_settings(target).model_copy(update={
        "supabase_secret_key": SecretStr(config.get("CLIENTLAUNCH_SUPABASE_SECRET_KEY") or "") if uses_model else None,
        "generation_provider": "gemini", "groq_api_key": None,
        "gemini_api_key": SecretStr(config.get("CLIENTLAUNCH_GEMINI_API_KEY") or "") if uses_model else None,
        "contract_analysis_timeout_seconds": 90, "langsmith_api_key": None, "langsmith_tracing": False,
    })
    if uses_model:
        supabase_api_key(settings, admin=True)
        require_gemini_api_key(settings)
    params = operator_parameters(target, settings)
    roles = bootstrap.custom_connections(params, config)
    require(bootstrap.private_env() == original, "Local configuration changed during setup.")
    pdf = atlas_sow()
    parsed = parse_pdf(pdf)
    if phase in {"resume", "recovery"}:
        require(parsed.sha256 == receipt.get("sha256"), "The Atlas PDF differs from the retained fixture.")
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        with bootstrap.connect(params) as operator:
            bootstrap.verify_session(operator, params, "postgres")
            engine = app.state.runtime_database.engine
            with _read(engine) as db:
                runtime = business_database_url(settings, purpose="runtime")
                bootstrap.verify_session(db.connection.driver_connection, {"host": runtime.host, **runtime.query},
                                         bootstrap.RUNTIME)
                row = db.exec_driver_sql("""
                    SELECT auth_user_id,id,display_name FROM clientlaunch.profiles
                      WHERE organization_id=%s AND role='manager' AND is_active AND auth_user_id IS NOT NULL
                """, (NEXORA_ID,)).one()
            require(row[2] == "Alex Morgan", "The existing Nexora manager does not match.")
            manager = ManagerContext(row[0], row[1], NEXORA_ID, row[2], "manager", NEXORA.organization.name)
            token = await sign_in(settings, manager.auth_user_id, *prompt_login())
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://in-process",
                                         headers={"Authorization": f"Bearer {token}"}, trust_env=False) as http:
                verify_response(await timed_get(http, ME_PATH, "Manager context", token), 200, ManagerProfile(
                    profile_id=manager.profile_id, organization_id=manager.organization_id, display_name=manager.display_name,
                    organization_name=manager.organization_name, role="manager",
                ))
                client = await _request(http, "GET", f"/api/v1/clients/{CLIENT_ID}", 200)
                require((client["id"], client["code"], client["name"], client["is_active"]) ==
                        (str(CLIENT_ID), CLIENT_CODE, CLIENT, True), "The scoped Atlas seed record differs.")
                require(bootstrap.private_env() == original, "Local configuration changed before the write phase.")
                require(operator.execute("""
                    SELECT pg_try_advisory_lock(pg_catalog.hashtextextended('clientlaunch:m3:atlas-verification',0))
                """).fetchone() == (True,), "Another Atlas verification is active.")
                _check_hosted_revision(roles[bootstrap.MIGRATOR])
                before = _inventory(engine, operator)
                if phase == "inspect":
                    return await _inspect(http, before, receipt)
                if phase == "recovery":
                    return await recover(http, settings, engine, operator, manager, receipt_path, receipt, parsed, before)
                if phase == "resume":
                    return await resume(http, engine, operator, manager, receipt_path, receipt, parsed, before)
                require(tuple(len(before[k]) for k in ("documents", "versions", "objects")) == (1, 2, 2)
                        and before["documents"][0]["title"] == ACME_TITLE and before["contracts"] == (0, 0, 0),
                        "Hosted starting inventory differs from the postflight baseline.")
                receipt_path.parent.mkdir(parents=True, exist_ok=False)
                nonce = UUID(receipt["keys"]["upload"])
                fixture = Fixture(nonce, upload_identity(manager, nonce, None, TITLE, pdf), pdf)
                return await exercise(http, token, engine, operator, manager, receipt_path, receipt, fixture, parsed, before)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--target", required=True, choices=(TARGET,))
    parser.add_argument("--phase", required=True, choices=("e2e", "resume", "recovery", "inspect"))
    parser.add_argument("--initiation-id", type=UUID, help="Exact retained initiation to resume.")
    parser.add_argument("--confirm-live", action="store_true")
    parser.add_argument("--confirm-free-tier", action="store_true")
    args = parser.parse_args(argv)
    if not args.confirm_live or (args.phase in {"e2e", "resume"} and not args.confirm_free_tier):
        parser.error("Separate live approval and --confirm-live are required. E2E and resume require --confirm-free-tier.")
    if (args.phase == "resume") != (args.initiation_id is not None):
        parser.error("--initiation-id is required only for resume.")
    receipt_path = REPO / ".cache" / "m3-atlas-verification" / args.target / "state.json"
    old_level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        require(sys.stdin.isatty(), "Run in an interactive terminal for secure sign-in.")
        require(not any(key.upper().startswith(("PG", "CLIENTLAUNCH_")) for key in os.environ),
                "Remove process configuration overrides before verification.")
        if args.phase == "e2e":
            require(not receipt_path.parent.exists(), "A local Atlas run already exists. Review its receipt before any new request.")
            receipt = {"target": args.target, "keys": {key: str(uuid4()) for key in
                       ("upload", "create", "correct", "stale", "confirm", "recovery")}}
        else:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            require(receipt.get("target") == args.target, "The Atlas receipt target differs.")
            if args.phase == "resume":
                _require_resume_receipt(receipt, args.initiation_id)
            if args.phase == "recovery":
                require(receipt.get("pending") is None and receipt.get("e2e_inventory") and not receipt.get("recovery_started"),
                        "The Atlas receipt does not authorize a first recovery scenario.")
        passed = asyncio.run(_run(args.target, args.phase, receipt_path, receipt))
        print(f"Atlas {args.phase} verification {'passed' if passed else 'requires review of the recorded evaluation or state'}.")
        return 0 if passed else 1
    except (ManagerError, EOFError, KeyboardInterrupt) as error:
        print(f"Atlas verification stopped. {error}" if isinstance(error, ManagerError) else "Atlas verification interrupted.")
        return 1
    except Exception:
        print("Atlas verification stopped after an unconfirmed result. Preserve the receipt and inspect scoped state.")
        return 1
    finally:
        logging.disable(old_level)


if __name__ == "__main__":
    raise SystemExit(main())
